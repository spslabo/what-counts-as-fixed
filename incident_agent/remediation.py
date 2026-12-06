"""The agent's single repair capability, bound to the configured demo target."""
from __future__ import annotations

from datetime import datetime, timezone

from . import db
from .config import Target


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def restore_orders_writes(target: Target, refresh_existing_sessions: bool) -> dict:
    if not isinstance(refresh_existing_sessions, bool):
        raise TypeError('refresh_existing_sessions must be a boolean')
    started = _now()
    db.set_read_only_default(target, False)
    terminated = db.refresh_app_sessions(target) if refresh_existing_sessions else 0
    return {
        'setting_applied': 'default_transaction_read_only reset to server default',
        'remaining_overrides': db.role_overrides(target),
        'fresh_session_read_only': db.fresh_session_read_only(target),
        'refresh_requested': refresh_existing_sessions,
        'sessions_terminated': terminated,
        'started_at': started,
        'finished_at': _now(),
    }
