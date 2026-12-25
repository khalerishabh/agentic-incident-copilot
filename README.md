# Agentic Incident Copilot (LangGraph + MCP)

[![ci](https://github.com/khalerishabh/agentic-incident-copilot/actions/workflows/ci.yml/badge.svg)](https://github.com/khalerishabh/agentic-incident-copilot/actions/workflows/ci.yml)

An on-call assistant. An alert fires, a supervisor agent fans out to log, metrics and code
agents, they gather evidence through MCP servers, an RCA writer drafts a root cause and a fix,
and a human must approve before anything runs.

## Layout

```
demo/                    sandbox microservices we break on purpose (demos and tests)
  common/                JSON logging, Prometheus metrics, chaos (fault injection)
  services/              gateway, orders, payments, inventory
  inject.py              CLI to enable/disable faults
  loadgen.py             steady background traffic
src/mcp_servers/         read-only MCP servers (FastMCP, streamable HTTP)
  common/                retrying HTTP client, input validation, tool error handling
  logs/      :9101       list_services, error_summary, search_logs, trace_request
                         backends: Loki (default) or local files (dev only)
  metrics/   :9102       compare_services, service_red, red_timeline, resource_usage,
                         upstream_errors, upstream_latency, run_promql (Prometheus HTTP API)
  github/    :9103       service_repos, recent_commits, commit_diff
  runbook/   :9104       search_runbooks, list_runbooks, get_runbook
                         backends: pgvector hybrid search (default) or in-memory keyword
src/copilot/             the LangGraph agent
  state.py               typed state (Alert, Evidence, RootCause, ProposedFix)
  graph.py               supervisor -> investigators -> rca_writer -> approval -> executor
  nodes/approval.py      guardrails + interrupt() for human-in-the-loop
  guardrails.py          allow-list for write actions
  budget.py              per-incident token budget
  api.py                 FastAPI: /alerts webhook, /queue, /incidents/{id},
                         /incidents/{id}/decision, /healthz, /readyz, /metrics
  incident_queue.py      one investigation at a time, duplicates dropped
  investigation.py       runs one investigation inside one trace
  tracing.py             OpenTelemetry spans for agents, LLM calls and tool calls
  config.py              typed settings from copilot.yaml, overridable by COPILOT_* env vars
  telemetry.py           JSON logs tagged with incident_id, Prometheus counters
copilot.yaml             all non-secret configuration
infra/                   Prometheus scrape + alert rules, Alertmanager webhook
runbooks/                markdown runbooks for the RAG server
evals/                   incident catalog with ground truth, scoring, eval runner
tests/                   guardrail and graph tests
```

## Quick start (Windows, PowerShell)

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
copy .env.example .env
ollama pull nomic-embed-text             # runbook embeddings, once

pytest                                   # unit tests, no infra needed
docker compose up -d --build --wait      # demo app, observability, Postgres, MCP servers
```

`--wait` returns once every service with a health check is healthy. Then try a fault:

```powershell
python -m demo.inject enable payments error_rate --param probability=0.4
python scripts/mcp_call.py metrics upstream_errors window=1m
python scripts/mcp_call.py logs error_summary service=payments
python -m demo.inject disable payments error_rate
```

### What runs where

| Service | Port | Notes |
|---------|------|-------|
| gateway, orders, payments, inventory | 8000-8003 | demo app with fault injection |
| prometheus, alertmanager | 9090, 9093 | |
| loki, alloy | 3100, 12345 | Alloy ships demo container logs to Loki |
| postgres (pgvector) | `POSTGRES_PORT`, default 5432 | copilot state and runbook index |
| mcp-logs, mcp-metrics, mcp-github, mcp-runbook | 9101-9104 | one image, health-checked |
| copilot | 8080 | receives Alertmanager webhooks and investigates |
| phoenix (optional) | 6006 | trace viewer, `--profile tracing` |

Inside the stack the MCP servers reach Loki, Prometheus and Postgres by service name; Compose
sets those URLs, so `copilot.yaml` keeps the `localhost` URLs for running servers directly
on your machine. The runbook server indexes `runbooks/` at startup and uses the Ollama on
your machine (`OLLAMA_URL`, default `http://host.docker.internal:11434`). Set
`RUNBOOKS_BACKEND=keyword` in `.env` to skip embeddings.

To work on one MCP server outside Docker, stop its container first so the port is free:
`docker compose stop mcp-logs`, then `python -m mcp_servers.logs.server`.

### From alert to proposed fix, hands-off

The `copilot` container receives Alertmanager's webhooks, so an injected fault is
investigated without running anything by hand:

```powershell
python -m demo.inject enable payments error_rate --param probability=0.4
docker compose logs -f copilot        # "incident queued", then "investigation finished"
```

When payments fails, gateway and orders fire the same alert. Alertmanager groups alerts by
name, and the copilot treats each group as one incident, named after the alert that fired
first and listing the others: one investigation instead of three. Investigations run one
at a time, because on one GPU two at once only finish later; a burst of alerts waits in a
queue (`queue.max_pending`), and Alertmanager's repeats of an incident already queued,
running or investigated are dropped. `GET /queue` shows what is running and waiting, and
`GET /incidents/{id}` the result.

The model runs in Ollama on your machine, reached at `OLLAMA_URL`. To run the API outside
Docker instead, `docker compose stop copilot`, then
`uvicorn copilot.api:app --app-dir src --port 8080`, and point Alertmanager's webhook at
`http://host.docker.internal:8080/alerts`.

### Tracing

Every investigation can be recorded as one OpenTelemetry trace: a span per agent, LLM call
and tool call, with prompts, replies, tool inputs and outputs, token counts and timings.
Spans follow the OpenInference conventions, so Phoenix shows them as agent, LLM and tool
steps. Phoenix runs as one optional container:

```powershell
docker compose --profile tracing up -d    # starts Phoenix next to the stack
# in .env: COPILOT_TRACING__ENABLED=true, then: docker compose up -d copilot
```

Open http://localhost:6006. Investigations from `scripts/investigate.py` appear there too.
Any OTLP/HTTP backend works instead (Langfuse, Grafana Tempo, Jaeger): set
`tracing.otlp_endpoint`, and `OTEL_EXPORTER_OTLP_TRACES_HEADERS` for its credentials.
`tracing.capture_content: false` keeps prompts and tool outputs out of traces and records
only structure, timings and token counts.

### End-to-end tests

With the stack up, `E2E=1 pytest tests/e2e` (PowerShell: `$env:E2E="1"; pytest tests/e2e`)
injects a real fault and checks it through the MCP servers: metrics trace it to payments,
the errors reach the logs tools through Loki, and runbook search finds the right runbook.
CI runs the same tests on every push.

## Configuration

Everything a team customises lives in `copilot.yaml`: the services the copilot may act on,
LLM provider and model, MCP server URLs, token budget, guardrails and executor backend.
Any value can be overridden with an environment variable such as `COPILOT_LLM__MODEL`.

Secrets never go in `copilot.yaml`. Keys named like `*_token`, `*_api_key`, `*_password`,
`*_secret` or `postgres_url` make startup fail on purpose. Put them in `.env` or the
environment instead (see `.env.example`).

An empty `services` list means no fix can target anything, so a misconfigured install is safe.

## Integrations

Each MCP server talks to one kind of system through a backend chosen in `copilot.yaml`.
Every backend call has a timeout and retries timeouts, connection errors, 429 and 502-504
with exponential backoff. Other errors fail fast. Failures reach the agent as readable tool
errors (for example `logs/loki: unavailable after 3 attempts (timed out) (temporary, retry later)`)
instead of crashing the run. Tool inputs such as service names and request ids are validated
before any query is built.

### Logs

| Backend | Use for | How it finds a service |
|---------|---------|------------------------|
| `loki`  | the demo stack and real installs | stream label set by `service_label` |
| `file`  | quick local runs only | `<directory>/<service>.log` |

Field names inside log lines are configurable under `integrations.logs.fields`, so any JSON
log schema works. Loki multi-tenancy (`tenant_id`) and basic auth are supported; the password
comes only from `COPILOT_INTEGRATIONS__LOGS__LOKI__PASSWORD`.

The demo stack runs Loki on `:3100` and Grafana Alloy on `:12345`. Alloy ships the stdout of
every container labelled `incident.copilot.logs: "true"` to Loki, with a `service` label taken
from the Compose service name. To ship your own services' logs, add that label to them.

### Metrics

Queries use the Prometheus HTTP API, so Prometheus, Mimir, Thanos and VictoriaMetrics all work.
Metric and label names live under `integrations.metrics.names`, so services instrumented
with other conventions (for example Spring's `http_server_requests_seconds_count` with a `code`
label) need only config changes. The tools do the arithmetic a small model gets wrong, and
return hints rather than verdicts:

- `compare_services` puts error percentage, p95, CPU and memory for every service side by
  side, with `errors_elevated`, `latency_elevated` and `cpu_busy` flags from the thresholds
  in config. Percentages, not ratios: qwen3:8b once read a 0.40 ratio as below 5%.
- `red_timeline` reports when errors and p95 first rose and stayed up, to line a problem
  up with deploys and log events.
- `upstream_errors` names `likely_origins`: failing callees whose own downstream calls are
  healthy. When payments fails, orders and gateway fail too; this points at payments.
- `upstream_latency` does the same for slowness, from the callers' own timing of their
  calls (`upstream_duration_bucket`; set it to null if your services do not record one).
  When inventory is slow, orders and gateway are slow too; this points at inventory.

`run_promql` is an escape hatch for the agent. Turn it off with `allow_raw_promql: false`.

### Code

Each service maps to a repository and the paths that hold its code (`services[].repo`,
`paths`, optional `branch`), so `recent_commits` returns only commits that touched that
service. `commit_diff` lists the service's own files first, skips lock files and binaries,
and caps patch size per file and per commit. Set `GITHUB_TOKEN` to a read-only token;
without one GitHub allows 60 requests an hour. `api_url` supports GitHub Enterprise Server.

### Runbooks

Markdown files in `runbooks/` are split into sections (each keeps its heading path, such as
"Diagnosis > Database") and stored in the copilot's Postgres with pgvector. Search fuses two
rankings: vector similarity, which matches meaning ("memory keeps growing" finds "memory
leak"), and full-text search, which matches exact words, so pasted error messages such as
`QueuePool limit reached` always hit. If the embedding model is unreachable, search keeps
working on text alone and says so in its result.

```powershell
ollama pull nomic-embed-text          # once; or switch to OpenAI in copilot.yaml
python -m mcp_servers.runbook.index   # after adding or editing runbooks
```

Indexing is incremental: only new or changed sections are embedded, and sections of deleted
runbooks are removed. Changing the embedding model or dimensions rebuilds the index. The
server's `/readyz` returns 503 until the index has content. Set `backend: keyword` to skip
Postgres and embeddings entirely.

Database tests run when `COPILOT_TEST_POSTGRES_URL` points at a Postgres with pgvector
(CI provides one); otherwise they are skipped.

Each MCP server also serves `/healthz` and `/readyz`; `/readyz` checks its backend.

## Agents and the local model

The copilot runs on local open-source models served by Ollama; nothing leaves your network.
`copilot.yaml` defaults to `qwen3:8b` with an 8K context, sized for an 8 GB GPU: the
context's KV cache shares VRAM with the weights, and a model that spills into system RAM
becomes far slower. Check with `ollama ps` that the model runs at `100% GPU`.

Each investigator runs a bounded tool-calling loop (`src/copilot/agent/loop.py`) over only
its own MCP server's tools. The loop is built for small models:

- an unknown tool name, malformed arguments, a tool error or a timeout comes back to the
  model as readable text, so it can correct itself instead of the run crashing
- an identical repeated call is answered from the earlier result instead of running again
- step, tool-failure and token limits (`agents:` in `copilot.yaml`) end runaway loops,
  and the run records why it stopped
- structured results use Ollama's JSON-schema constrained decoding, then validation,
  with one retry that shows the model the exact validation error

### How an incident is investigated

Agents run one after another, each seeing what the earlier ones concluded:

1. **metrics** compares services and follows failing calls to the likely origin.
2. **logs** is pointed at that suspect and asked to confirm or refute it, following
   `downstream_failures` (errors a service logged because a service it called failed)
   until it reaches the service where the errors start.
3. **code** checks recent commits to the suspected service.
4. **runbooks** are searched with the symptoms found, without an LLM call.
5. the **RCA writer** decides the root cause and one fix for a human to approve.

On a single GPU, parallel agents would queue anyway, so running them in sequence costs
nothing and lets each agent build on the last. In early runs on qwen3:8b, a logs agent
investigating alone blamed the service named in the alert even though that service's own
logs said a downstream call failed; given the metrics lead and `downstream_failures`, it
follows the chain instead.

Findings are validated before they are accepted: a finding that names a suspect without
evidence, or claims more than 0.3 confidence with none, is sent back with the reason.
Service names are constrained to the configured services. A failed agent becomes a report
saying so, and the incident continues with what the others found; with no evidence at all,
the proposed fix is `none` and no approval is requested.

Run a whole investigation against the live stack (nothing is executed; it stops at approval):

```powershell
python scripts/investigate.py HighErrorRate gateway "5xx rate above 5%"
```

Try one agent against a running MCP server:

```powershell
python scripts/agent_smoke.py metrics "HighErrorRate on gateway. Where do errors start?"
```

It prints every tool call with its timing, why the loop stopped, tokens used, the answer,
and a structured finding.

## Evaluation

`evals/incidents.yaml` lists faults with the answer the copilot must find: the service,
the fault category, and the fixes that would help. The eval injects each fault into the
live stack, waits for its alert to fire, investigates it with every model given, and
scores the result:

```powershell
docker compose up -d --build --wait
docker compose stop copilot              # it would investigate the same alerts on the GPU
python -m evals.run_eval --models qwen3:8b llama3.1:8b
python -m evals.run_eval --incidents inc-001 --quiet 60   # one quick incident
```

Before each incident every fault is cleared, the eval waits for alerts to clear and then a
quiet period (`--quiet`, 300 s), so the agents' look-back window holds only that incident.
Models take turns going first, and each is loaded before it is timed.

Each run is scored on:

- **diagnosis**: root-cause service, category and culprit commit match the ground truth
- **fix**: an action that would help, aimed at the faulty service
- **grounding**: every evidence item cites a tool the agent really called, and every
  number it states appears in what that agent's tools returned. This catches invented and
  misquoted numbers; a wrong claim without a number still needs a human look.
- time, tokens and tool-call failures

The checks read the same OpenTelemetry spans that tracing exports, so the eval scores
exactly what Phoenix shows. Results go to `evals/results/<run>/`: `rows.jsonl` with every
detail, and `summary.md` comparing the models, listing each incident and every claim not
found in a tool output.

## Operating the copilot

| Endpoint   | Purpose                                                  |
|------------|----------------------------------------------------------|
| `/healthz` | process is alive                                         |
| `/readyz`  | Postgres is reachable; returns 503 otherwise             |
| `/metrics` | `copilot_incidents_total`, `copilot_incidents_queued`, `copilot_incidents_skipped_total`, `copilot_approvals_total`, `copilot_tool_call_failures_total`, `copilot_tokens_used_total`, investigation time |
| `/alerts`  | Alertmanager webhook; one incident per notification       |
| `/queue`   | the incident being investigated and how many are waiting  |

Logs are JSON on stdout, one line per event, with `incident_id` on every line of an investigation.

## Development

```powershell
pip install -e ".[dev]" mypy types-PyYAML
ruff check .
ruff format .
mypy
pytest
```

CI runs the same checks on every push and pull request, with a pgvector Postgres for the
database tests, then starts the full Docker Compose stack and runs the end-to-end tests.

## Design rules worth defending

- Agents only ever get read-only MCP tools. Write actions live in the `executor` node,
  which is reachable only after `interrupt()` returns an approval. Safety is enforced by graph
  structure, not by prompting.
- Guardrails run twice: before showing a fix to a human, and again in the executor, because state
  can change between pause and resume.
- MCP servers return summaries and capped results, never raw log dumps, to protect the token budget.
- Faults are visible only through symptoms. Chaos endpoints are excluded from logs so the eval
  cannot leak the answer.

## Roadmap

Self-hosted product, targeting Docker Compose and Kubernetes, with approvals in Slack.

- M0 Foundations: config file, CI, health and metrics (done)
- M1 Pluggable integrations: Loki, Prometheus, GitHub, runbooks on pgvector
- M2 Real agents: LLM provider abstraction, token budgets, structured RCA, Langfuse tracing
- M3 Slack approval flow (Socket Mode), audit log
- M4 Docker and Kubernetes executors with dry-run, idempotency and post-fix verification
- M5 Alert deduplication, concurrency limits, restart recovery
- M6 One-command install, Helm chart, docs
- M7 Injected-incident regression suite in CI (starts with M2)

Later: web dashboard and mobile app for approvals.
