"""Incident-response agent for the "What Counts as Fixed?" talk. Heavy modules load on first use."""
from __future__ import annotations

from importlib import import_module
from typing import Any

from .config import SafeError, Target

__version__ = '0.1.0'

_EXPORTS = {
    'reset': 'environment',
    'restore': 'environment',
    'restore_orders_writes': 'remediation',
    'AgentResult': 'agent',
    'run_agent': 'agent',
    'run_agent_sync': 'agent',
    'Telemetry': 'telemetry',
    'setup_telemetry': 'telemetry',
    'get_telemetry': 'telemetry',
    'shutdown_telemetry': 'telemetry',
}

__all__ = ['SafeError', 'Target', '__version__', *_EXPORTS]


def __getattr__(name: str) -> Any:
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
    return getattr(import_module(f'.{module}', __name__), name)
