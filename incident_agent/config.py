"""Deployment target and credential loading. Values never come from model output."""
from __future__ import annotations

import base64
import json
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

CONFIG_DIR = Path(os.environ.get('WCAF_CONFIG_DIR', Path.home() / '.config' / 'what-counts-as-fixed'))


class SafeError(RuntimeError):
    """An error whose message is safe to show: it never contains subprocess output or secrets."""


@dataclass(frozen=True)
class Target:
    context: str = field(default_factory=lambda: os.environ.get('WCAF_KUBE_CONTEXT', ''))
    namespace: str = field(default_factory=lambda: os.environ.get('WCAF_NAMESPACE', 'grot-my-demo'))
    cluster_label: str = field(default_factory=lambda: os.environ.get('WCAF_CLUSTER_LABEL', 'my-demo'))
    postgres_deployment: str = 'grot-postgres'
    database: str = 'orders'
    app_role: str = 'grot_orders'

    def kubectl(self, *args: str) -> list[str]:
        context = ['--context', self.context] if self.context else []
        return ['kubectl', *context, '-n', self.namespace, '--request-timeout=15s', *args]


def run(args: list[str], data: str | None = None, timeout: int = 45) -> str:
    result = subprocess.run(args, input=data, text=True, capture_output=True, timeout=timeout)
    if result.returncode:
        raise SafeError(f'Command failed: {args[0]} {" ".join(a for a in args[1:6] if not a.startswith("-"))}')
    return result.stdout


def load_env_file(name: str) -> dict[str, str]:
    """Read KEY=VALUE lines from a file in CONFIG_DIR. Missing file -> empty dict."""
    path = CONFIG_DIR / name
    values: dict[str, str] = {}
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith('#') and '=' in line:
                key, value = line.split('=', 1)
                values[key.strip()] = value.strip()
    return values


def cluster_secret(target: Target, name: str) -> dict[str, str]:
    """Decode a Kubernetes Secret in memory. Never print or persist the result."""
    raw = json.loads(run(target.kubectl('get', 'secret', name, '-o', 'json')))
    return {k: base64.b64decode(v).decode() for k, v in (raw.get('data') or {}).items()}
