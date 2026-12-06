"""Experiment environment control: put the demo into the known incident state, or back to healthy."""
from __future__ import annotations

import contextlib
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from . import db
from .config import SafeError, Target

STATE_DIR = Path.home() / '.local' / 'state' / 'what-counts-as-fixed'


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextlib.contextmanager
def _lock(target: Target):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    path = STATE_DIR / f'{target.context or "current"}-{target.namespace}.lock'
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise SafeError(f'Environment is locked by another run: remove {path} if no run is active') from None
    os.close(fd)
    try:
        yield
    finally:
        path.unlink(missing_ok=True)


def _healthy(target: Target) -> dict:
    db.set_read_only_default(target, False)
    terminated = db.refresh_app_sessions(target)
    time.sleep(3)
    if db.role_overrides(target) or db.fresh_session_read_only(target) != 'off':
        raise SafeError('Could not restore the writable default for the Orders role')
    return {'sessions_refreshed': terminated, 'healthy_at': _now()}


def restore(target: Target | None = None) -> dict:
    """Return the Orders database role to its known-good writable state and refresh its sessions."""
    target = target or Target()
    with _lock(target):
        return {'state': 'healthy', 'context': target.context, 'namespace': target.namespace, **_healthy(target)}


def reset(target: Target | None = None, settle_s: int = 5) -> dict:
    """Restore healthy, then apply the read-only fault so every run starts from the same incident state."""
    target = target or Target()
    with _lock(target):
        healthy = _healthy(target)
        db.set_read_only_default(target, True)
        terminated = db.refresh_app_sessions(target)
        time.sleep(settle_s)
        if db.fresh_session_read_only(target) != 'on':
            raise SafeError('Fault did not take effect: fresh Orders sessions are still writable')
        return {
            'state': 'incident',
            'context': target.context,
            'namespace': target.namespace,
            'cluster_label': target.cluster_label,
            'healthy_at': healthy['healthy_at'],
            'fault_applied_at': _now(),
            'sessions_refreshed': terminated,
        }
