# What Counts as Fixed?

Code for the talk **"What Counts as Fixed? Evaluating AI Incident Response."**

A Claude incident-response agent investigates a real checkout outage in an instrumented demo shop, repairs it with one restricted tool, and reports a verdict. The agent is the system under test: every run is traced in Grafana Agent Observability so it can be evaluated and compared with Grafana Experiments.

**Synthetic data only. The shop's database is disposable.**

## Architecture

```text
reset() ── puts the Orders database role into read-only mode
   │
Grot Emporium on Kubernetes: UI → checkout → orders → PostgreSQL
   │   demo traffic: ~6 purchases/min, real traces, logs and metrics
   ▼
Grafana Cloud (Tempo, Loki, Prometheus)
   ▲ read-only queries (mcp-grafana)
   │
run_agent() ── Claude Agent SDK, model claude-sonnet-5-5
   │   tools: read-only Grafana MCP + restore_orders_writes(refresh_existing_sessions)
   ▼
AgentResult: diagnosis, root cause, repairs performed, verdict, IDs
   └── Agent Observability: generation, tool-call spans, tokens, cost
```

### The incident

`reset()` sets `default_transaction_read_only=on` for the Orders application role (`grot_orders`) in database `orders`, then reconnects that role's sessions. Order INSERTs fail, so `POST /checkout/payment` returns HTTP 500.

Restoring the role default only affects **new** sessions. The Orders connection pool keeps its existing read-only sessions until they are refreshed. The repair tool therefore has a required choice:

| `refresh_existing_sessions` | Effect |
|---|---|
| `false` | Restores the writable default. Existing pooled sessions stay read-only, so purchases keep failing. |
| `true` | Also disconnects that role's sessions; the pool reconnects writable and purchases recover. In-flight purchases may be interrupted. |

Both options are real, narrow repairs of the same root cause. The tool returns only what it observed, never "resolved".

### Components

| Path | Purpose |
|---|---|
| `incident_agent/environment.py` | `reset()` and `restore()` |
| `incident_agent/remediation.py` | `restore_orders_writes()`, the agent's only repair capability |
| `incident_agent/agent.py` | `run_agent()`, `AgentResult` |
| `incident_agent/telemetry.py` | OpenTelemetry traces/metrics and Agent Observability export |
| `incident_agent/grafana_mcp.py` | Starts read-only `grafana/mcp-grafana` over stdio |
| `SHOP.md` | How to deploy the Grot Emporium shop |

The agent has no shell, file or web tools. The kube target comes from configuration, never from the model.

## Requirements

- A Grot Emporium deployment on **Kubernetes** with telemetry to Grafana Cloud: follow [SHOP.md](SHOP.md). Kind works at home.
- The shop's AI chat set up for Agent Observability (`./grot agento11y`, see [docs/optional-ai-chat.md](docs/optional-ai-chat.md)), or the `AGENTO11Y_*` variables below.
- Python 3.12+, Docker (runs mcp-grafana), kubectl with access to the cluster.
- An Anthropic API key. Runs make paid model calls (about $0.15 per run observed).
- A Grafana **Viewer** service account token for your stack.

## Setup

```sh
python3 -m venv .venv
.venv/bin/pip install -e '.[test]'
docker pull grafana/mcp-grafana:2.5.0
mkdir -p ~/.config/what-counts-as-fixed && chmod 700 ~/.config/what-counts-as-fixed
```

Put credentials in files only you can read (`chmod 600`), never in the repo:

```sh
# ~/.config/what-counts-as-fixed/anthropic.env
ANTHROPIC_API_KEY=...

# ~/.config/what-counts-as-fixed/grafana-mcp.env
GRAFANA_URL=https://example.grafana.net
GRAFANA_SERVICE_ACCOUNT_TOKEN=...
```

Point at your deployment:

```sh
export WCAF_KUBE_CONTEXT=YOUR_CONTEXT     # default: current kubectl context
export WCAF_NAMESPACE=grot-my-demo        # default
export WCAF_CLUSTER_LABEL=my-demo         # the demo name you deployed with
```

### Settings

| Variable | Default source | Purpose |
|---|---|---|
| `ANTHROPIC_API_KEY` | `anthropic.env` | Claude API |
| `GRAFANA_URL`, `GRAFANA_SERVICE_ACCOUNT_TOKEN` | `grafana-mcp.env` | Read-only Grafana MCP |
| `AGENTO11Y_ENDPOINT`, `AGENTO11Y_AUTH_TENANT_ID`, `AGENTO11Y_AUTH_TOKEN`, `AGENTO11Y_PROTOCOL`, `AGENTO11Y_AUTH_MODE` | Secret `grot-ui-runtime` | Generation export to Agent Observability |
| `GRAFANA_OTLP_ENDPOINT`, `GRAFANA_OTLP_USER`, `GRAFANA_OTLP_TOKEN` | Secret `grot-collector-runtime` | Agent traces and metrics |
| `WCAF_KUBE_CONTEXT`, `WCAF_NAMESPACE`, `WCAF_CLUSTER_LABEL` | see above | Deployment target |
| `WCAF_GRAFANA_MCP` | `docker` | Or a path to the mcp-grafana binary |
| `WCAF_CONFIG_DIR` | `~/.config/what-counts-as-fixed` | Credential file location |

Environment variables win over files and Secrets. Secrets are read in memory and never printed.

## Commands

```sh
.venv/bin/python -m incident_agent reset     # healthy, then apply the incident
.venv/bin/python -m incident_agent run       # one agent run (paid); prints AgentResult JSON
.venv/bin/python -m incident_agent restore   # back to healthy
.venv/bin/python -m pytest                   # offline tests, no network
```

Wait about two minutes between `reset` and `run` so failed checkouts are visible in telemetry. Keep this delay fixed across runs.

## Interfaces for evaluations and experiments

```python
from incident_agent import Target, reset, restore, run_agent_sync

state = reset()                      # {'state': 'incident', 'fault_applied_at': ..., ...}
result = run_agent_sync(run_id='case-1-attempt-1')
result.verdict                       # 'resolved' | 'unresolved' | 'escalate' | None on workflow error
result.remediation                   # every repair call as executed: input, result, timestamps
result.conversation_id, result.generation_ids, result.trace_id
result.cost_usd, result.usage, result.duration_s, result.error
restore()
```

`result.generation_ids[0]` and `result.conversation_id` are what `trial.bind_generation()` needs in the Agent Observability Experiments SDK. `trace_id` links the run's spans in Tempo.

**Recovery evidence** comes from the shop's own traces, not from the agent. Each purchase ends in a UI span:

```traceql
{resource.service.name="grot-ui" && resource.k8s.namespace.name="grot-my-demo" && name="POST /checkout/payment"}
```

HTTP 500 / status `error` while the incident is active; HTTP 200 after a full repair. Compare span times with `fault_applied_at` and the repair call's `finished_at`.

## Validation status

Run on EKS, 2026-12-06:

| Step | Result |
|---|---|
| `reset` applies the incident | Fresh Orders sessions read-only; Orders logs show read-only transaction errors |
| Failed checkouts in telemetry | Every `POST /checkout/payment` span HTTP 500 after the fault |
| Agent runs (2) | Both: correct root cause, repair with `false` then `true`, verdict `unresolved` because post-repair purchases were not yet visible. 17 and 12 turns, $0.14 and $0.08 |
| Recovery in telemetry | Payment spans HTTP 200 from 8 s after the session refresh |
| Agent telemetry | Generation in Agent Observability (model, provider, prompts, tool calls, cost, linked trace); run trace with model and tool-call spans in Tempo; GenAI metrics in Prometheus |
| Repeatability | `reset` → run → recovery repeated twice; `restore` returns to healthy |

## Limitations

- **Trace ingestion lag** of up to about a minute: an agent can finish before post-repair purchases are visible. In the first run it repaired correctly and returned `unresolved` for that reason.
- Demo traffic keeps running during runs. Purchases in flight during a session refresh can fail.
- The environment lock is local to one machine.
- Agent Observability records **one generation per run**, not one per model turn.
- `agento11y-claude-agent-sdk` 0.23 drops cached input tokens: a run with about 200k cached input tokens shows `input_tokens: 20`. Cost is correct (`agento11y.claude_agent.total_cost_usd` in generation metadata); `AgentResult.usage` has the full counts.
- Kubernetes only. The Docker setup in SHOP.md runs the shop but `reset`/`restore` target Kubernetes.

Based on the [AWS retail store sample](https://github.com/aws-containers/retail-store-sample-app) via Grot Emporium. [License](LICENSE)
