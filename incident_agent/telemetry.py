"""OpenTelemetry providers and the agento11y client for the incident agent. Credentials stay in memory."""
from __future__ import annotations

import atexit
import base64
import os
import threading
from collections.abc import Callable, Mapping

from agento11y import AuthConfig, Client, ClientConfig, ContentCaptureMode, GenerationExportConfig
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from .config import SafeError, Target, cluster_secret

SERVICE_NAME = 'wcaf-incident-agent'
AGENT_NAME = 'wcaf-incident-agent'
AGENT_VERSION = '0.1.0'
AGENTO11Y_SECRET = 'grot-ui-runtime'
AGENTO11Y_KEYS = ('AGENTO11Y_ENDPOINT', 'AGENTO11Y_PROTOCOL', 'AGENTO11Y_AUTH_MODE',
                  'AGENTO11Y_AUTH_TENANT_ID', 'AGENTO11Y_AUTH_TOKEN')
AGENTO11Y_REQUIRED = ('AGENTO11Y_ENDPOINT', 'AGENTO11Y_AUTH_TOKEN')
OTLP_SECRET = 'grot-collector-runtime'
OTLP_KEYS = ('GRAFANA_OTLP_ENDPOINT', 'GRAFANA_OTLP_USER', 'GRAFANA_OTLP_TOKEN')

SecretLoader = Callable[[Target, str], dict[str, str]]


def resolve_settings(target: Target, keys: tuple[str, ...], required: tuple[str, ...], secret_name: str,
                     env: Mapping[str, str] | None = None,
                     secret_loader: SecretLoader = cluster_secret) -> dict[str, str]:
    """Environment variables win; the cluster Secret is read only when the environment is incomplete."""
    env = os.environ if env is None else env
    values = {k: env[k] for k in keys if env.get(k)}
    if any(not values.get(k) for k in required):
        try:
            secret = secret_loader(target, secret_name)
        except SafeError:
            secret = {}
        values = {**{k: secret[k] for k in keys if secret.get(k)}, **values}
    missing = [k for k in required if not values.get(k)]
    if missing:
        raise SafeError(f'Telemetry settings missing: {", ".join(missing)} '
                        f'(set environment variables or provide Secret {secret_name})')
    return values


def agento11y_auth(settings: Mapping[str, str]) -> AuthConfig:
    mode = (settings.get('AGENTO11Y_AUTH_MODE') or 'basic').strip().lower()
    tenant = settings.get('AGENTO11Y_AUTH_TENANT_ID', '')
    token = settings.get('AGENTO11Y_AUTH_TOKEN', '')
    if mode == 'basic':
        if not tenant:
            raise SafeError('AGENTO11Y_AUTH_TENANT_ID is required for basic auth')
        return AuthConfig(mode='basic', tenant_id=tenant, basic_user=tenant, basic_password=token)
    if mode == 'bearer':
        return AuthConfig(mode='bearer', tenant_id=tenant, bearer_token=token)
    if mode in ('tenant', 'none'):
        return AuthConfig(mode=mode, tenant_id=tenant)
    raise SafeError(f'Unsupported AGENTO11Y_AUTH_MODE: {mode}')


def otlp_headers(settings: Mapping[str, str]) -> dict[str, str]:
    pair = f'{settings["GRAFANA_OTLP_USER"]}:{settings["GRAFANA_OTLP_TOKEN"]}'.encode()
    return {'Authorization': 'Basic ' + base64.b64encode(pair).decode()}


def otlp_url(endpoint: str, signal: str) -> str:
    return f'{endpoint.rstrip("/")}/v1/{signal}'


class Telemetry:
    """Tracer and meter providers plus the agento11y client. Its repr never shows credentials."""

    def __init__(self, tracer_provider: TracerProvider, meter_provider: MeterProvider, client: Client,
                 secret_values: tuple[str, ...]) -> None:
        self.tracer_provider = tracer_provider
        self.meter_provider = meter_provider
        self.client = client
        self.tracer = tracer_provider.get_tracer('incident_agent', AGENT_VERSION)
        self._secret_values = secret_values

    def __repr__(self) -> str:
        return f'Telemetry(service={SERVICE_NAME!r})'

    def scrub(self, text: str) -> str:
        for value in self._secret_values:
            if value:
                text = text.replace(value, '[redacted]')
        return text

    def flush(self) -> None:
        self.client.flush()
        self.tracer_provider.force_flush()
        self.meter_provider.force_flush()

    def shutdown(self) -> None:
        try:
            self.client.shutdown()
        finally:
            self.tracer_provider.shutdown()
            self.meter_provider.shutdown()


def setup_telemetry(target: Target | None = None, env: Mapping[str, str] | None = None,
                    secret_loader: SecretLoader = cluster_secret) -> Telemetry:
    """Build providers first, then the agento11y client that uses them."""
    target = target or Target()
    otlp = resolve_settings(target, OTLP_KEYS, OTLP_KEYS, OTLP_SECRET, env, secret_loader)
    gen = resolve_settings(target, AGENTO11Y_KEYS, AGENTO11Y_REQUIRED, AGENTO11Y_SECRET, env, secret_loader)
    auth = agento11y_auth(gen)
    headers = otlp_headers(otlp)
    resource = Resource.create({
        'service.name': SERVICE_NAME,
        'service.namespace': 'what-counts-as-fixed',
        'service.version': AGENT_VERSION,
        'cluster': target.cluster_label,
        'wcaf.target.namespace': target.namespace,
    })
    tracer_provider = TracerProvider(resource=resource)
    tracer_provider.add_span_processor(BatchSpanProcessor(
        OTLPSpanExporter(endpoint=otlp_url(otlp['GRAFANA_OTLP_ENDPOINT'], 'traces'), headers=headers)))
    reader = PeriodicExportingMetricReader(
        OTLPMetricExporter(endpoint=otlp_url(otlp['GRAFANA_OTLP_ENDPOINT'], 'metrics'), headers=headers))
    meter_provider = MeterProvider(resource=resource, metric_readers=[reader])
    client = Client(ClientConfig(
        generation_export=GenerationExportConfig(
            protocol=gen.get('AGENTO11Y_PROTOCOL') or 'http',
            endpoint=gen['AGENTO11Y_ENDPOINT'],
            auth=auth,
        ),
        content_capture=ContentCaptureMode.FULL,
        agent_name=AGENT_NAME,
        agent_version=AGENT_VERSION,
        tags={'cluster': target.cluster_label, 'app': 'grot-emporium'},
        tracer_provider=tracer_provider,
        meter_provider=meter_provider,
    ))
    secrets = tuple(v for v in (gen.get('AGENTO11Y_AUTH_TOKEN'), otlp.get('GRAFANA_OTLP_TOKEN'),
                                headers['Authorization'].split(' ', 1)[1]) if v)
    return Telemetry(tracer_provider, meter_provider, client, secrets)


_lock = threading.Lock()
_shared: Telemetry | None = None


def get_telemetry(target: Target | None = None) -> Telemetry:
    """One Telemetry per process, shut down at exit."""
    global _shared
    with _lock:
        if _shared is None:
            _shared = setup_telemetry(target)
            atexit.register(shutdown_telemetry)
        return _shared


def shutdown_telemetry() -> None:
    global _shared
    with _lock:
        telemetry, _shared = _shared, None
    if telemetry is not None:
        telemetry.shutdown()
