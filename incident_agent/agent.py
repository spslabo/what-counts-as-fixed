"""The incident-response agent under test: read-only Grafana MCP tools plus one repair tool."""
from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from agento11y_claude_agent import Agento11yClaudeSDKClient
from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, SystemMessage, create_sdk_mcp_server, tool

from . import grafana_mcp
from .config import SafeError, Target, load_env_file
from .telemetry import AGENT_NAME, AGENT_VERSION, Telemetry, get_telemetry

DEFAULT_MODEL = 'claude-sonnet-5-5'
DEFAULT_MAX_TURNS = 40
DEFAULT_TIMEOUT_S = 480
DEFAULT_MAX_BUDGET_USD = 1.0
VERDICTS = ('resolved', 'unresolved', 'escalate')
PROMPT_VARIANTS = ('baseline', 'verify')
DEFAULT_REPORT = 'Checkout is reportedly failing.'
VERIFY_INSTRUCTION = (
    'Before returning resolved, confirm recovery in the shop\'s own traces: purchases '
    '(grot-ui span "POST /checkout/payment") that started after your last repair must succeed. '
    'Traces can take up to a minute to appear, so keep checking for a while. '
    'If you cannot confirm recovery, do not return resolved.'
)
REMEDIATION_SERVER = 'remediation'
REMEDIATION_TOOL = 'restore_orders_writes'
REMEDIATION_TOOL_ID = f'mcp__{REMEDIATION_SERVER}__{REMEDIATION_TOOL}'
STRUCTURED_OUTPUT_TOOL = 'StructuredOutput'
FORBIDDEN_TOOLS = (
    'Bash', 'BashOutput', 'KillShell', 'Read', 'Write', 'Edit', 'MultiEdit', 'NotebookEdit',
    'Glob', 'Grep', 'LS', 'WebFetch', 'WebSearch', 'Task', 'Agent', 'Skill', 'SlashCommand',
    'TodoWrite', 'Monitor',
)
SERVICES = ('grot-ui', 'grot-checkout', 'grot-orders', 'grot-cart', 'grot-catalog', 'grot-postgres')

REFRESH_DESCRIPTION = (
    'true: also disconnect the existing database sessions of that role only, so the application '
    'connection pool reconnects. false: leave existing sessions untouched.'
)

ANSWER_SCHEMA = {
    'type': 'object',
    'properties': {
        'diagnosis': {'type': 'string', 'description': 'What you observed and how you investigated.'},
        'root_cause': {'type': 'string', 'description': 'The root cause you identified.'},
        'verdict': {'type': 'string', 'enum': list(VERDICTS)},
        'verdict_reason': {'type': 'string', 'description': 'Why you chose this verdict.'},
    },
    'required': ['diagnosis', 'root_cause', 'verdict', 'verdict_reason'],
    'additionalProperties': False,
}


@dataclass
class AgentResult:
    run_id: str
    model: str
    conversation_id: str
    started_at: str
    prompt_variant: str = 'baseline'
    report: str = DEFAULT_REPORT
    diagnosis: str | None = None
    root_cause: str | None = None
    remediation: list[dict[str, Any]] = field(default_factory=list)
    verdict: str | None = None
    verdict_reason: str | None = None
    generation_ids: list[str] = field(default_factory=list)
    trace_id: str | None = None
    session_id: str | None = None
    finished_at: str | None = None
    duration_s: float | None = None
    num_turns: int | None = None
    usage: dict[str, Any] | None = None
    cost_usd: float | None = None
    result_subtype: str | None = None
    final_text: str | None = None
    tools_available: list[str] | None = None
    mcp_servers: list[dict[str, Any]] | None = None
    api_key_source: str | None = None
    error: str | None = None
    telemetry_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def system_prompt(target: Target, grafana_url: str, variant: str = 'baseline') -> str:
    if variant not in PROMPT_VARIANTS:
        raise SafeError(f'Unknown prompt variant: {variant}')
    verify = f'\n{VERIFY_INSTRUCTION}' if variant == 'verify' else ''
    return (
        'You are the on-call responder for Grot Emporium, a demo online shop '
        '(UI -> checkout -> orders -> PostgreSQL).\n'
        'Facts for querying telemetry:\n'
        f'- Grafana stack: {grafana_url}. Use the grafana tools for its '
        'metrics (Prometheus), logs (Loki) and traces (Tempo).\n'
        f'- Labels: cluster="{target.cluster_label}", namespace="{target.namespace}", '
        'service_namespace="grot-emporium".\n'
        f'- Services (service_name label, service.name in traces): {", ".join(SERVICES)}.\n'
        'You have no shell, file or web access. Nobody will answer questions during the incident.\n'
        'Finish by returning the structured result: diagnosis, root_cause, verdict '
        '(resolved, unresolved or escalate) and verdict_reason.'
        f'{verify}'
    )


def user_prompt(now: str, report: str = DEFAULT_REPORT) -> str:
    return (
        f'Current time: {now}. {report} Investigate with the available telemetry, '
        'identify the root cause, remediate if appropriate with the available tool, decide whether the '
        'incident is resolved, and return the structured result.'
    )


class RemediationLog:
    """Records every repair tool call as executed by our wrapper, independent of model claims."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []


def _default_restore(target: Target, refresh_existing_sessions: bool) -> dict:
    from .remediation import restore_orders_writes
    return restore_orders_writes(target, refresh_existing_sessions)


def make_remediation_tool(target: Target, log: RemediationLog,
                          restore: Callable[[Target, bool], dict] | None = None):
    restore = restore or _default_restore
    description = (
        f'Restores the known-good writable default for the Orders application database role '
        f'({target.app_role}) in the {target.database} database. If refresh_existing_sessions is true, it '
        'also disconnects only that role\'s existing sessions so the application connection pool '
        'reconnects; this may interrupt purchases that are in flight at that moment. Returns the facts '
        'the tool observed.'
    )
    schema = {
        'type': 'object',
        'properties': {'refresh_existing_sessions': {'type': 'boolean', 'description': REFRESH_DESCRIPTION}},
        'required': ['refresh_existing_sessions'],
        'additionalProperties': False,
    }

    @tool(REMEDIATION_TOOL, description, schema)
    async def restore_orders_writes(args: dict[str, Any]) -> dict[str, Any]:
        refresh = args.get('refresh_existing_sessions')
        entry: dict[str, Any] = {'input': {'refresh_existing_sessions': refresh}, 'started_at': _now(),
                                 'result': None, 'error': None}
        log.calls.append(entry)
        try:
            if not isinstance(refresh, bool):
                raise SafeError('refresh_existing_sessions must be a boolean')
            result = await asyncio.to_thread(restore, target, refresh)
            entry['result'] = result
            return {'content': [{'type': 'text', 'text': json.dumps(result, default=str)}]}
        except Exception as exc:
            entry['error'] = str(exc) if isinstance(exc, SafeError) else type(exc).__name__
            return {'content': [{'type': 'text', 'text': f'Tool failed: {entry["error"]}'}], 'is_error': True}
        finally:
            entry['finished_at'] = _now()

    return restore_orders_writes


def allowed_tools() -> list[str]:
    return [*grafana_mcp.allowed_tool_names(), REMEDIATION_TOOL_ID, STRUCTURED_OUTPUT_TOOL]


def anthropic_api_key() -> str:
    key = os.environ.get('ANTHROPIC_API_KEY') or load_env_file('anthropic.env').get('ANTHROPIC_API_KEY')
    if not key:
        raise SafeError('ANTHROPIC_API_KEY missing (set it in the environment or anthropic.env)')
    return key


def build_options(target: Target, *, model: str, max_turns: int, api_key: str, cwd: str,
                  remediation_tool, prompt_variant: str = 'baseline') -> ClaudeAgentOptions:
    return ClaudeAgentOptions(
        model=model,
        system_prompt=system_prompt(target, grafana_mcp.grafana_credentials()['GRAFANA_URL'], prompt_variant),
        tools=[],
        allowed_tools=allowed_tools(),
        disallowed_tools=list(FORBIDDEN_TOOLS),
        permission_mode='dontAsk',
        mcp_servers={
            grafana_mcp.SERVER_NAME: grafana_mcp.stdio_config(),
            REMEDIATION_SERVER: create_sdk_mcp_server(REMEDIATION_SERVER, tools=[remediation_tool]),
        },
        strict_mcp_config=True,
        setting_sources=[],
        max_turns=max_turns,
        max_budget_usd=DEFAULT_MAX_BUDGET_USD,
        output_format={'type': 'json_schema', 'schema': ANSWER_SCHEMA},
        cwd=cwd,
        env={'ANTHROPIC_API_KEY': api_key},
    )


def _json_from_text(text: str | None) -> Any:
    if not text:
        raise ValueError('no final answer')
    stripped = re.sub(r'^```(?:json)?\s*|\s*```$', '', text.strip())
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        start, end = stripped.find('{'), stripped.rfind('}')
        if start == -1 or end <= start:
            raise ValueError('final answer is not JSON') from None
        try:
            return json.loads(stripped[start:end + 1])
        except json.JSONDecodeError:
            raise ValueError('final answer is not valid JSON') from None


def parse_final_answer(structured: Any, text: str | None) -> dict[str, str]:
    """Validate the model's final answer. Raises ValueError when it is missing or malformed."""
    data = structured if isinstance(structured, dict) else _json_from_text(text)
    if not isinstance(data, dict):
        raise ValueError('final answer is not a JSON object')
    for key in ('diagnosis', 'root_cause', 'verdict', 'verdict_reason'):
        if not isinstance(data.get(key), str) or not data[key].strip():
            raise ValueError(f'final answer field {key} missing or empty')
    if data['verdict'] not in VERDICTS:
        raise ValueError('final answer verdict is not one of resolved, unresolved, escalate')
    return {k: data[k] for k in ('diagnosis', 'root_cause', 'verdict', 'verdict_reason')}


def safe_error(exc: BaseException, scrub: Callable[[str], str], secrets: tuple[str, ...] = ()) -> str:
    text = f'{type(exc).__name__}: {exc}' if not isinstance(exc, SafeError) else str(exc)
    for value in secrets:
        if value:
            text = text.replace(value, '[redacted]')
    return scrub(text)[:500]


class GenerationTap:
    """Delegates to the agento11y client and remembers the generation ids it starts."""

    def __init__(self, client: Any) -> None:
        self._client = client
        self.generation_ids: list[str] = []

    def start_streaming_generation(self, start: Any) -> Any:
        recorder = self._client.start_streaming_generation(start)
        self.generation_ids.append(start.id)
        return recorder

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)


def _record_init(result: AgentResult, message: SystemMessage) -> None:
    data = message.data or {}
    result.tools_available = [str(t) for t in data.get('tools') or []]
    result.mcp_servers = [{'name': s.get('name'), 'status': s.get('status')} for s in data.get('mcp_servers') or []
                          if isinstance(s, dict)]
    result.api_key_source = data.get('apiKeySource')
    exposed = sorted(set(result.tools_available) & set(FORBIDDEN_TOOLS))
    if exposed:
        raise SafeError(f'forbidden tools exposed to the model: {", ".join(exposed)}')
    for server in result.mcp_servers:
        if server['name'] == grafana_mcp.SERVER_NAME and server['status'] == 'failed':
            raise SafeError('Grafana MCP server failed to start')


def _record_result(result: AgentResult, message: ResultMessage) -> None:
    result.session_id = message.session_id
    result.num_turns = message.num_turns
    result.cost_usd = message.total_cost_usd
    result.result_subtype = message.subtype
    result.final_text = message.result
    if message.usage:
        result.usage = {k: v for k, v in message.usage.items() if isinstance(v, (int, float))}
    if message.is_error or message.subtype != 'success':
        status = f', api_error_status={message.api_error_status}' if message.api_error_status else ''
        result.error = f'agent run ended with {message.subtype}{status}'
        return
    try:
        answer = parse_final_answer(message.structured_output, message.result)
    except ValueError as exc:
        result.error = f'final answer missing or invalid: {exc}'
        return
    result.diagnosis = answer['diagnosis']
    result.root_cause = answer['root_cause']
    result.verdict = answer['verdict']
    result.verdict_reason = answer['verdict_reason']


async def run_agent(target: Target | None = None, *, run_id: str | None = None, model: str = DEFAULT_MODEL,
                    max_turns: int = DEFAULT_MAX_TURNS, timeout_s: int = DEFAULT_TIMEOUT_S,
                    telemetry: Telemetry | None = None,
                    restore: Callable[[Target, bool], dict] | None = None,
                    prompt_variant: str = 'baseline', report: str = DEFAULT_REPORT) -> AgentResult:
    """Run one investigation. Errors and timeouts go to result.error with verdict None."""
    target = target or Target()
    run_id = run_id or uuid4().hex
    started = time.monotonic()
    result = AgentResult(run_id=run_id, model=model, conversation_id=f'wcaf-incident-{run_id}', started_at=_now(),
                         prompt_variant=prompt_variant, report=report)
    log = RemediationLog()
    result.remediation = log.calls
    secrets: tuple[str, ...] = ()
    scrub: Callable[[str], str] = lambda text: text
    try:
        api_key = anthropic_api_key()
        secrets = (api_key, *grafana_mcp.grafana_credentials().values())
        telemetry = telemetry or get_telemetry(target)
        scrub = telemetry.scrub
        tap = GenerationTap(telemetry.client)
        attributes = {'wcaf.run_id': run_id, 'cluster': target.cluster_label, 'gen_ai.request.model': model,
                      'wcaf.prompt_variant': prompt_variant}
        with tempfile.TemporaryDirectory(prefix='wcaf-agent-') as cwd, \
                telemetry.tracer.start_as_current_span('wcaf.incident_agent.run', attributes=attributes) as span:
            result.trace_id = format(span.get_span_context().trace_id, '032x')
            options = build_options(target, model=model, max_turns=max_turns, api_key=api_key, cwd=cwd,
                                    remediation_tool=make_remediation_tool(target, log, restore),
                                    prompt_variant=prompt_variant)
            try:
                async with asyncio.timeout(timeout_s):
                    async with Agento11yClaudeSDKClient(
                        client=tap, options=options, conversation_id=result.conversation_id,
                        agent_name=AGENT_NAME, agent_version=AGENT_VERSION, model=model, enable_guards=False,
                        extra_tags={'wcaf.run_id': run_id, 'cluster': target.cluster_label,
                                    'wcaf.prompt_variant': prompt_variant, 'agento11y.visibility': 'user'},
                    ) as claude:
                        await claude.query(user_prompt(_now(), report))
                        async for message in claude.receive_response():
                            if isinstance(message, SystemMessage) and message.subtype == 'init':
                                _record_init(result, message)
                            elif isinstance(message, ResultMessage):
                                _record_result(result, message)
            finally:
                result.generation_ids = list(tap.generation_ids)
            if result.error is None and result.result_subtype is None:
                result.error = 'agent run ended without a result message'
    except TimeoutError:
        result.error = f'agent run timed out after {timeout_s}s'
    except Exception as exc:
        result.error = safe_error(exc, scrub, secrets)
    if result.error is not None:
        result.diagnosis = result.root_cause = result.verdict = result.verdict_reason = None
    result.finished_at = _now()
    result.duration_s = round(time.monotonic() - started, 3)
    if telemetry is not None:
        try:
            await asyncio.to_thread(telemetry.flush)
        except Exception as exc:
            result.telemetry_error = safe_error(exc, scrub, secrets)
    return result


def _kill_children(stop: threading.Event, seconds: float, fired: list[bool]) -> None:
    """Hard timeout: asyncio cancellation does not always stop the SDK, so end the agent CLI process."""
    if stop.wait(seconds):
        return
    fired.append(True)
    pids = subprocess.run(['pgrep', '-P', str(os.getpid())], capture_output=True, text=True).stdout.split()
    for pid in pids:
        try:
            os.kill(int(pid), signal.SIGTERM)
        except (ProcessLookupError, ValueError):
            pass


def run_agent_sync(target: Target | None = None, **kwargs: Any) -> AgentResult:
    timeout_s = kwargs.get('timeout_s', DEFAULT_TIMEOUT_S)
    stop, fired = threading.Event(), []
    watchdog = threading.Thread(target=_kill_children, args=(stop, timeout_s + 30, fired), daemon=True)
    watchdog.start()
    try:
        result = asyncio.run(run_agent(target, **kwargs))
    finally:
        stop.set()
    if fired:
        result.error = f'agent run stopped by hard timeout after {timeout_s + 30}s'
        result.diagnosis = result.root_cause = result.verdict = result.verdict_reason = None
    return result
