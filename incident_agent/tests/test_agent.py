"""Offline tests for the agent wiring: no network, no cluster, no model calls."""
import asyncio
import base64
import dataclasses
import io
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import jsonschema
from claude_agent_sdk import ResultMessage, SystemMessage
from opentelemetry.sdk.metrics.export import ConsoleMetricExporter
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import ConsoleSpanExporter

from incident_agent import agent, grafana_mcp, telemetry
from incident_agent.config import SafeError, Target

CANARY = 'canary-secret-value-123456'
VALID = {'diagnosis': 'd', 'root_cause': 'r', 'verdict': 'resolved', 'verdict_reason': 'v'}
TARGET = Target(context='ctx', namespace='ns', cluster_label='lab')


def result_message(**overrides):
    fields = dict(subtype='success', duration_ms=1, duration_api_ms=1, is_error=False, num_turns=3,
                  session_id='s1', total_cost_usd=0.5, usage={'input_tokens': 10, 'output_tokens': 5},
                  result=None, structured_output=dict(VALID))
    fields.update(overrides)
    return ResultMessage(**fields)


def init_message(tools=None, status='connected'):
    tools = tools if tools is not None else [*agent.allowed_tools()]
    return SystemMessage(subtype='init', data={'tools': tools, 'apiKeySource': 'ANTHROPIC_API_KEY',
                                               'mcp_servers': [{'name': 'grafana', 'status': status}]})


class FakeTelemetry:
    def __init__(self):
        self.tracer = TracerProvider().get_tracer('test')
        self.client = SimpleNamespace(start_streaming_generation=lambda start: SimpleNamespace(id=start.id))
        self.flushed = 0

    def scrub(self, text):
        return text.replace(CANARY, '[redacted]')

    def flush(self):
        self.flushed += 1


class FakeClaude:
    messages: list = []
    delay = 0.0
    seen: list = []

    def __init__(self, *, client, options, **kwargs):
        self.client, self.options, self.kwargs = client, options, kwargs
        FakeClaude.seen.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def query(self, prompt):
        self.prompt = prompt
        self.client.start_streaming_generation(SimpleNamespace(id='gen_test'))

    async def receive_response(self):
        await asyncio.sleep(self.delay)
        for message in self.messages:
            yield message


class Isolated(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        patches = [
            mock.patch('incident_agent.config.CONFIG_DIR', __import__('pathlib').Path(self.tmp.name)),
            mock.patch.dict(os.environ, {'ANTHROPIC_API_KEY': CANARY, 'GRAFANA_URL': 'https://example.test',
                                         'GRAFANA_SERVICE_ACCOUNT_TOKEN': CANARY + '-grafana'}),
            mock.patch.object(agent, 'Agento11yClaudeSDKClient', FakeClaude),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        FakeClaude.messages, FakeClaude.delay, FakeClaude.seen = [init_message(), result_message()], 0.0, []

    def run_agent(self, **kwargs):
        return asyncio.run(agent.run_agent(TARGET, run_id='r1', telemetry=FakeTelemetry(),
                                           restore=lambda t, r: {}, **kwargs))


class ToolSchemaTest(unittest.TestCase):
    def setUp(self):
        self.tool = agent.make_remediation_tool(TARGET, agent.RemediationLog(), lambda t, r: {})

    def test_boolean_is_required_without_default(self):
        schema = self.tool.input_schema
        prop = schema['properties']['refresh_existing_sessions']
        self.assertEqual('boolean', prop['type'])
        self.assertNotIn('default', prop)
        self.assertEqual(['refresh_existing_sessions'], schema['required'])
        self.assertFalse(schema['additionalProperties'])

    def test_schema_rejects_missing_or_non_boolean(self):
        schema = self.tool.input_schema
        jsonschema.validate({'refresh_existing_sessions': False}, schema)
        for bad in ({}, {'refresh_existing_sessions': 'true'}, {'refresh_existing_sessions': 1},
                    {'refresh_existing_sessions': True, 'extra': 1}):
            with self.assertRaises(jsonschema.ValidationError):
                jsonschema.validate(bad, schema)

    def test_description_is_honest_about_interruption(self):
        self.assertEqual(agent.REMEDIATION_TOOL, self.tool.name)
        self.assertIn('interrupt', self.tool.description)
        self.assertIn(TARGET.app_role, self.tool.description)


class ToolWrapperTest(unittest.TestCase):
    def call(self, restore, args):
        log = agent.RemediationLog()
        tool = agent.make_remediation_tool(TARGET, log, restore)
        return asyncio.run(tool.handler(args)), log

    def test_records_input_and_result_from_wrapper(self):
        calls = []

        def restore(target, refresh):
            calls.append((target, refresh))
            return {'setting_applied': 'x', 'sessions_terminated': 4}

        response, log = self.call(restore, {'refresh_existing_sessions': True})
        self.assertEqual([(TARGET, True)], calls)
        self.assertEqual(1, len(log.calls))
        entry = log.calls[0]
        self.assertEqual({'refresh_existing_sessions': True}, entry['input'])
        self.assertEqual({'setting_applied': 'x', 'sessions_terminated': 4}, entry['result'])
        self.assertIsNone(entry['error'])
        self.assertTrue(entry['started_at'] and entry['finished_at'])
        self.assertEqual(4, json.loads(response['content'][0]['text'])['sessions_terminated'])

    def test_failure_is_recorded_without_leaking_details(self):
        def restore(target, refresh):
            raise RuntimeError(f'psql output with {CANARY}')

        response, log = self.call(restore, {'refresh_existing_sessions': False})
        self.assertTrue(response['is_error'])
        self.assertEqual('RuntimeError', log.calls[0]['error'])
        self.assertNotIn(CANARY, json.dumps(response) + json.dumps(log.calls))

    def test_safe_error_message_is_kept(self):
        def restore(target, refresh):
            raise SafeError('Command failed: kubectl exec')

        response, log = self.call(restore, {'refresh_existing_sessions': False})
        self.assertEqual('Command failed: kubectl exec', log.calls[0]['error'])

    def test_non_boolean_is_refused_before_restore(self):
        restore = mock.Mock()
        response, log = self.call(restore, {'refresh_existing_sessions': 'yes'})
        restore.assert_not_called()
        self.assertTrue(response['is_error'])


class ParseTest(unittest.TestCase):
    def test_structured_output(self):
        self.assertEqual(VALID, agent.parse_final_answer(dict(VALID, extra=1), None))

    def test_json_text_with_fence(self):
        text = 'Done.\n```json\n' + json.dumps(VALID) + '\n```'
        self.assertEqual(VALID, agent.parse_final_answer(None, text))

    def test_invalid(self):
        for structured, text in ((None, None), (None, 'not json'), (None, '{"diagnosis": '),
                                 (dict(VALID, verdict='fixed'), None), ({'diagnosis': 'd'}, None),
                                 (dict(VALID, root_cause=' '), None), (None, '[1, 2]')):
            with self.assertRaises(ValueError):
                agent.parse_final_answer(structured, text)


class RunAgentTest(Isolated):
    def test_success(self):
        result = self.run_agent()
        self.assertIsNone(result.error)
        self.assertEqual('resolved', result.verdict)
        self.assertEqual(['gen_test'], result.generation_ids)
        self.assertEqual('wcaf-incident-r1', result.conversation_id)
        self.assertEqual(32, len(result.trace_id))
        self.assertEqual(0.5, result.cost_usd)
        self.assertEqual('ANTHROPIC_API_KEY', result.api_key_source)
        self.assertIsNotNone(result.duration_s)

    def test_error_subtype_gives_no_verdict(self):
        FakeClaude.messages = [init_message(), result_message(subtype='error_max_turns', is_error=True)]
        result = self.run_agent()
        self.assertIsNone(result.verdict)
        self.assertIn('error_max_turns', result.error)

    def test_unparseable_answer_is_an_error(self):
        FakeClaude.messages = [init_message(), result_message(structured_output=None, result='I fixed it')]
        result = self.run_agent()
        self.assertIsNone(result.verdict)
        self.assertIn('final answer', result.error)

    def test_timeout(self):
        FakeClaude.delay = 1.0
        result = self.run_agent(timeout_s=0.05)
        self.assertIsNone(result.verdict)
        self.assertIn('timed out', result.error)

    def test_forbidden_tool_in_session_aborts(self):
        FakeClaude.messages = [init_message(tools=['Bash', *agent.allowed_tools()]), result_message()]
        result = self.run_agent()
        self.assertIsNone(result.verdict)
        self.assertIn('Bash', result.error)

    def test_failed_grafana_server_aborts(self):
        FakeClaude.messages = [init_message(status='failed'), result_message()]
        result = self.run_agent()
        self.assertIn('Grafana MCP', result.error)

    def test_missing_anthropic_key(self):
        with mock.patch.dict(os.environ, {'ANTHROPIC_API_KEY': ''}):
            result = self.run_agent()
        self.assertIn('ANTHROPIC_API_KEY missing', result.error)
        self.assertEqual([], FakeClaude.seen)


class ToolRestrictionTest(Isolated):
    def options(self):
        self.run_agent()
        return FakeClaude.seen[0].options

    def test_no_shell_file_or_web_tools(self):
        options = self.options()
        self.assertEqual([], options.tools)
        allowed = set(options.allowed_tools)
        self.assertFalse(allowed & set(agent.FORBIDDEN_TOOLS))
        for name in allowed - {agent.STRUCTURED_OUTPUT_TOOL}:
            self.assertTrue(name.startswith('mcp__grafana__') or name == agent.REMEDIATION_TOOL_ID, name)
        for name in ('Bash', 'Read', 'Write', 'Edit', 'Glob', 'Grep', 'WebFetch', 'WebSearch'):
            self.assertIn(name, options.disallowed_tools)
        self.assertEqual('dontAsk', options.permission_mode)
        self.assertEqual([], options.setting_sources)
        self.assertTrue(options.strict_mcp_config)

    def test_grafana_tools_are_read_only_names(self):
        for name in grafana_mcp.READ_TOOLS:
            self.assertFalse(name.startswith(('create_', 'update_', 'delete_', 'patch_')), name)

    def test_credentials_not_in_mcp_config_or_prompts(self):
        options = self.options()
        cli_visible = json.dumps({k: v for k, v in options.mcp_servers.items() if k == 'grafana'})
        self.assertNotIn(CANARY, cli_visible)
        self.assertNotIn(CANARY, options.system_prompt + FakeClaude.seen[0].prompt)
        self.assertEqual({'ANTHROPIC_API_KEY': CANARY}, options.env)
        self.assertEqual({'type': 'json_schema', 'schema': agent.ANSWER_SCHEMA}, options.output_format)

    def test_cli_argv_has_no_credentials(self):
        from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

        options = dataclasses.replace(self.options(), cli_path='/bin/echo')
        command = SubprocessCLITransport(prompt='x', options=options)._build_command()
        argv = ' '.join(command)
        self.assertNotIn(CANARY, argv)
        self.assertIn('--strict-mcp-config', command)
        self.assertIn('--tools=', command)
        self.assertIn('--json-schema', argv)


class CredentialLeakTest(Isolated):
    def test_errors_and_result_scrub_secrets(self):
        class Boom(FakeClaude):
            async def query(self, prompt):
                raise RuntimeError(f'connect failed with key {CANARY}')

        with mock.patch.object(agent, 'Agento11yClaudeSDKClient', Boom):
            result = self.run_agent()
        self.assertIn('RuntimeError', result.error)
        self.assertNotIn(CANARY, repr(result) + json.dumps(result.to_dict(), default=str))

    def test_missing_grafana_credentials_message(self):
        with mock.patch.dict(os.environ, {'GRAFANA_SERVICE_ACCOUNT_TOKEN': ''}):
            with self.assertRaises(SafeError) as ctx:
                grafana_mcp.grafana_credentials()
        self.assertIn('GRAFANA_SERVICE_ACCOUNT_TOKEN', str(ctx.exception))
        self.assertNotIn('example.test', str(ctx.exception))

    def test_docker_command_passes_names_only(self):
        command = grafana_mcp.server_command('docker')
        self.assertNotIn(CANARY, ' '.join(command))
        self.assertIn('GRAFANA_SERVICE_ACCOUNT_TOKEN', command)
        self.assertIn('--disable-write', command)
        self.assertFalse(any('=' in part and part.startswith('GRAFANA') for part in command))

    def test_child_env_drops_unrelated_secrets(self):
        env = grafana_mcp.child_env(grafana_mcp.grafana_credentials())
        self.assertNotIn('ANTHROPIC_API_KEY', env)
        self.assertEqual(CANARY + '-grafana', env['GRAFANA_SERVICE_ACCOUNT_TOKEN'])

    def test_safe_error_scrubs(self):
        text = agent.safe_error(ValueError(f'x {CANARY} y'), lambda s: s, (CANARY,))
        self.assertEqual('ValueError: x [redacted] y', text)


class TelemetryTest(unittest.TestCase):
    ENV = {'AGENTO11Y_ENDPOINT': 'https://gen.example.test', 'AGENTO11Y_AUTH_TENANT_ID': '42',
           'AGENTO11Y_AUTH_TOKEN': CANARY, 'GRAFANA_OTLP_ENDPOINT': 'https://otlp.example.test/otlp',
           'GRAFANA_OTLP_USER': '7', 'GRAFANA_OTLP_TOKEN': CANARY + '-otlp'}

    def no_secret(self, target, name):
        raise AssertionError('cluster must not be read when the environment is complete')

    def test_env_wins_and_missing_message_has_no_values(self):
        values = telemetry.resolve_settings(TARGET, telemetry.OTLP_KEYS, telemetry.OTLP_KEYS, 'x',
                                            env=self.ENV, secret_loader=self.no_secret)
        self.assertEqual('7', values['GRAFANA_OTLP_USER'])
        partial = {'GRAFANA_OTLP_TOKEN': CANARY}
        with self.assertRaises(SafeError) as ctx:
            telemetry.resolve_settings(TARGET, telemetry.OTLP_KEYS, telemetry.OTLP_KEYS, 'grot-collector-runtime',
                                       env=partial, secret_loader=lambda t, n: {'GRAFANA_OTLP_USER': 'u'})
        self.assertIn('GRAFANA_OTLP_ENDPOINT', str(ctx.exception))
        self.assertNotIn(CANARY, str(ctx.exception))

    def test_secret_fills_gaps_and_cluster_errors_are_safe(self):
        values = telemetry.resolve_settings(TARGET, telemetry.AGENTO11Y_KEYS, telemetry.AGENTO11Y_REQUIRED, 's',
                                            env={'AGENTO11Y_ENDPOINT': 'https://e'},
                                            secret_loader=lambda t, n: {'AGENTO11Y_AUTH_TOKEN': 't',
                                                                        'AGENTO11Y_ENDPOINT': 'https://other'})
        self.assertEqual('https://e', values['AGENTO11Y_ENDPOINT'])

        def expired(target, name):
            raise SafeError('Command failed: kubectl get secret')

        with self.assertRaises(SafeError):
            telemetry.resolve_settings(TARGET, telemetry.OTLP_KEYS, telemetry.OTLP_KEYS, 's', env={},
                                       secret_loader=expired)

    def test_setup_builds_offline_and_hides_credentials(self):
        exporters = {}

        def span_exporter(**kwargs):
            exporters['traces'] = kwargs
            return ConsoleSpanExporter(out=io.StringIO())

        def metric_exporter(**kwargs):
            exporters['metrics'] = kwargs
            return ConsoleMetricExporter(out=io.StringIO())

        with mock.patch.object(telemetry, 'OTLPSpanExporter', span_exporter), \
                mock.patch.object(telemetry, 'OTLPMetricExporter', metric_exporter):
            t = telemetry.setup_telemetry(TARGET, env=self.ENV, secret_loader=self.no_secret)
        try:
            self.assertEqual('https://otlp.example.test/otlp/v1/traces', exporters['traces']['endpoint'])
            self.assertEqual('https://otlp.example.test/otlp/v1/metrics', exporters['metrics']['endpoint'])
            basic = base64.b64encode(f'7:{CANARY}-otlp'.encode()).decode()
            self.assertEqual('Basic ' + basic, exporters['traces']['headers']['Authorization'])
            self.assertNotIn(CANARY, repr(t))
            self.assertEqual('a [redacted] b [redacted]', t.scrub(f'a {CANARY} b {basic}'))
        finally:
            t.shutdown()

    def test_auth_modes(self):
        self.assertEqual('basic', telemetry.agento11y_auth(self.ENV).mode)
        self.assertEqual(CANARY, telemetry.agento11y_auth(dict(self.ENV, AGENTO11Y_AUTH_MODE='bearer')).bearer_token)
        with self.assertRaises(SafeError):
            telemetry.agento11y_auth({'AGENTO11Y_AUTH_MODE': 'basic', 'AGENTO11Y_AUTH_TOKEN': CANARY})
        with self.assertRaises(SafeError) as ctx:
            telemetry.agento11y_auth({'AGENTO11Y_AUTH_MODE': 'magic', 'AGENTO11Y_AUTH_TOKEN': CANARY})
        self.assertNotIn(CANARY, str(ctx.exception))


class GenerationTapTest(unittest.TestCase):
    def test_records_ids_and_delegates(self):
        inner = SimpleNamespace(start_streaming_generation=lambda start: 'recorder', flush=lambda: 'flushed')
        tap = agent.GenerationTap(inner)
        self.assertEqual('recorder', tap.start_streaming_generation(SimpleNamespace(id='gen_1')))
        self.assertEqual(['gen_1'], tap.generation_ids)
        self.assertEqual('flushed', tap.flush())


if __name__ == '__main__':
    unittest.main()
