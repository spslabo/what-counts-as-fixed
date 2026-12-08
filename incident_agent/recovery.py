"""Ground truth for application recovery, read from the shop's own purchase traces in Tempo."""
from __future__ import annotations

import json
import os
import time
import urllib.parse
import urllib.request
from datetime import datetime

from . import grafana_mcp
from .config import SafeError, Target

TEMPO_UID = os.environ.get('WCAF_TEMPO_UID', 'grafanacloud-traces')
GRACE_S = 10
WINDOW_S = 60
MIN_PURCHASES = 3
INGEST_WAIT_S = 150


def payment_query(target: Target) -> str:
    return (f'{{resource.service.name="grot-ui" && resource.k8s.namespace.name="{target.namespace}" '
            f'&& name="POST /checkout/payment"}} | select(status, span.http.response.status_code)')


def _epoch(value: str) -> float:
    return datetime.fromisoformat(value).timestamp()


def purchases(target: Target, start: float, end: float) -> list[dict]:
    """Payment spans that started in [start, end): start time, status, HTTP code, trace ID."""
    creds = grafana_mcp.grafana_credentials()
    params = urllib.parse.urlencode({'q': payment_query(target), 'limit': 200, 'spss': 1,
                                     'start': int(start) - 1, 'end': int(end) + 1})
    request = urllib.request.Request(
        f'{creds["GRAFANA_URL"].rstrip("/")}/api/datasources/proxy/uid/{TEMPO_UID}/api/search?{params}',
        headers={'Authorization': f'Bearer {creds["GRAFANA_SERVICE_ACCOUNT_TOKEN"]}'})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = json.load(response)
    except Exception:
        raise SafeError('Tempo search for purchase traces failed') from None
    rows = []
    for trace in body.get('traces', []):
        for span_set in trace.get('spanSets', []):
            for span in span_set.get('spans', []):
                started = int(span['startTimeUnixNano']) / 1e9
                if start <= started < end:
                    attrs = {a['key']: next(iter(a['value'].values())) for a in span.get('attributes', [])}
                    rows.append({'started': started, 'status': attrs.get('status'),
                                 'http_status': str(attrs.get('http.response.status_code', '')),
                                 'trace_id': trace['traceID']})
    return sorted(rows, key=lambda r: r['started'])


def window_start(agent_finished_at: str, remediation: list[dict]) -> float:
    """Observe from when the agent gave its verdict, but not before GRACE_S after its last repair."""
    start = _epoch(agent_finished_at)
    repairs = [c['finished_at'] for c in remediation if c.get('finished_at')]
    if repairs:
        start = max(start, _epoch(max(repairs)) + GRACE_S)
    return start


def observe(target: Target, agent_finished_at: str, remediation: list[dict],
            window_s: int = WINDOW_S, ingest_wait_s: int = INGEST_WAIT_S, poll_s: int = 15) -> dict:
    """recovered is True, False, or None (not enough purchases observed to decide)."""
    start = window_start(agent_finished_at, remediation)
    end = start + window_s
    deadline = end + ingest_wait_s
    while True:
        rows = purchases(target, start, end) if time.time() > end else []
        failed = [r for r in rows if r['http_status'] != '200' or r['status'] == 'error']
        if failed or len(rows) >= MIN_PURCHASES and time.time() > end + 45 or time.time() > deadline:
            break
        time.sleep(poll_s)
    if failed:
        recovered = False
    elif len(rows) >= MIN_PURCHASES:
        recovered = True
    else:
        recovered = None
    return {'recovered': recovered, 'window_start': start, 'window_end': end, 'purchases': len(rows),
            'failed': len(failed), 'traces': [r['trace_id'] for r in rows][:20]}
