"""PostgreSQL access through kubectl exec into the demo's database pod. Passwords stay inside the pod."""
from __future__ import annotations

import json

from .config import SafeError, Target, run


def sql(target: Target, statement: str, as_app: bool = False) -> str:
    user, password_var = (target.app_role, 'GROT_DB_APP_PASSWORD') if as_app else ('postgres', 'POSTGRES_PASSWORD')
    shell = (f'export PGPASSWORD="${password_var}"; '
             f'exec psql -h 127.0.0.1 -U {user} -d {target.database} -Atq -v ON_ERROR_STOP=1')
    return run(target.kubectl('exec', '-i', f'deploy/{target.postgres_deployment}', '--', 'sh', '-c', shell), statement)


def role_overrides(target: Target) -> list[str]:
    rows = json.loads(sql(target, f"""SELECT COALESCE(json_agg(s.setconfig), '[]'::json)
FROM pg_db_role_setting s WHERE s.setrole=(SELECT oid FROM pg_roles WHERE rolname='{target.app_role}')
AND (s.setdatabase=0 OR s.setdatabase=(SELECT oid FROM pg_database WHERE datname='{target.database}'));"""))
    return [value for row in rows for value in (row or []) if value.startswith('default_transaction_read_only=')]


def fresh_session_read_only(target: Target) -> str:
    return sql(target, 'SHOW transaction_read_only;', as_app=True).strip()


def app_sessions(target: Target) -> list[dict]:
    return json.loads(sql(target, f"""SELECT COALESCE(json_agg(json_build_object('pid',pid,'started',backend_start)), '[]'::json)
FROM pg_stat_activity WHERE usename='{target.app_role}' AND datname='{target.database}';"""))


def set_read_only_default(target: Target, enabled: bool) -> None:
    action = 'SET default_transaction_read_only = on' if enabled else 'RESET default_transaction_read_only'
    sql(target, f'ALTER ROLE {target.app_role} IN DATABASE {target.database} {action};')


def refresh_app_sessions(target: Target) -> int:
    out = sql(target, f"""SELECT count(*) FILTER (WHERE pg_terminate_backend(pid)) FROM pg_stat_activity
WHERE usename='{target.app_role}' AND datname='{target.database}' AND pid<>pg_backend_pid();""")
    try:
        return int(out.strip())
    except ValueError:
        raise SafeError('Unexpected session refresh result') from None
