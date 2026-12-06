"""Read-only mcp-grafana over stdio. Run as a module, it reads credentials itself and execs the server."""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

from .config import CONFIG_DIR, SafeError, load_env_file

SERVER_NAME = 'grafana'
IMAGE = 'grafana/mcp-grafana:2.5.0'
CREDENTIAL_KEYS = ('GRAFANA_URL', 'GRAFANA_SERVICE_ACCOUNT_TOKEN')
TOOL_CATEGORIES = ('search', 'datasource', 'prometheus', 'loki', 'tempo')
SERVER_FLAGS = (
    '-t', 'stdio',
    '--enabled-tools', ','.join(TOOL_CATEGORIES),
    '--disable-write',
    '--usage-stats=disabled',
    '--log-level', 'error',
)
READ_TOOLS = (
    'search_dashboards', 'search_folders',
    'list_datasources', 'get_datasource', 'check_datasources_health',
    'query_prometheus', 'query_prometheus_histogram', 'list_prometheus_metric_metadata',
    'list_prometheus_metric_names', 'list_prometheus_label_names', 'list_prometheus_label_values',
    'query_loki_logs', 'query_loki_stats', 'query_loki_patterns', 'list_loki_label_names',
    'list_loki_label_values', 'analyze_loki_labels',
    'search_tempo_traces', 'get_tempo_trace', 'diff_tempo_traces', 'query_tempo_metrics',
    'query_tempo_exceptions', 'list_tempo_attribute_names', 'list_tempo_attribute_values',
    'get_tempo_traceql_docs',
)
PASSTHROUGH_ENV = (
    'PATH', 'HOME', 'USER', 'LOGNAME', 'TMPDIR', 'LANG', 'SSL_CERT_FILE', 'SSL_CERT_DIR',
    'HTTPS_PROXY', 'HTTP_PROXY', 'NO_PROXY',
    'DOCKER_HOST', 'DOCKER_CONTEXT', 'DOCKER_CONFIG', 'DOCKER_CERT_PATH', 'DOCKER_TLS_VERIFY',
)


def allowed_tool_names() -> list[str]:
    return [f'mcp__{SERVER_NAME}__{name}' for name in READ_TOOLS]


def grafana_credentials() -> dict[str, str]:
    """GRAFANA_URL and token from grafana-mcp.env, overridden by same-named environment variables."""
    values = {k: v for k, v in load_env_file('grafana-mcp.env').items() if k in CREDENTIAL_KEYS and v}
    values.update({k: os.environ[k] for k in CREDENTIAL_KEYS if os.environ.get(k)})
    missing = [k for k in CREDENTIAL_KEYS if not values.get(k)]
    if missing:
        raise SafeError(f'Grafana MCP credentials missing: {", ".join(missing)} '
                        f'(set them in {CONFIG_DIR / "grafana-mcp.env"} or the environment)')
    return values


def server_command(runtime: str) -> list[str]:
    if runtime == 'docker':
        env_flags = [part for key in CREDENTIAL_KEYS for part in ('-e', key)]
        return ['docker', 'run', '--rm', '-i', *env_flags, IMAGE, *SERVER_FLAGS]
    binary = shutil.which(runtime) or runtime
    return [binary, *SERVER_FLAGS]


def child_env(credentials: dict[str, str]) -> dict[str, str]:
    env = {k: os.environ[k] for k in PASSTHROUGH_ENV if os.environ.get(k)}
    env.update({k: credentials[k] for k in CREDENTIAL_KEYS})
    return env


def stdio_config(runtime: str | None = None) -> dict:
    """MCP stdio config for Claude Code. It carries no credential values."""
    runtime = runtime or os.environ.get('WCAF_GRAFANA_MCP', 'docker')
    return {
        'type': 'stdio',
        'command': sys.executable,
        'args': ['-m', 'incident_agent.grafana_mcp'],
        'env': {
            'WCAF_CONFIG_DIR': str(CONFIG_DIR),
            'WCAF_GRAFANA_MCP': runtime,
            'PYTHONPATH': str(Path(__file__).resolve().parent.parent),
        },
    }


def main() -> None:
    try:
        credentials = grafana_credentials()
    except SafeError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(2)
    command = server_command(os.environ.get('WCAF_GRAFANA_MCP', 'docker'))
    os.execvpe(command[0], command, child_env(credentials))


if __name__ == '__main__':
    main()
