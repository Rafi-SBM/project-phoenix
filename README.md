# Project Phoenix

An experimental **autonomous self-healing system**: a FastAPI backend that
monitors components, detects failures, decides on recovery actions, and learns
from outcomes, paired with a React dashboard for observing and driving it.

> **Status.** The HTTP API, React dashboard and container stack run and are
> covered by CI; bearer-token **auth is enforced**; and core state (memory,
> agents, corrections, token revocations, healing targets/incidents) is
> **persisted to Postgres and survives restarts**. The self-healing loop is
> **real** — it monitors live targets and actually restarts failed containers
> through the Docker API (see below), not on simulated signals. See
> [Limitations](#limitations) for what's still rough.

## Self-healing (real)

The engine watches registered targets and recovers them on its own:

1. **Monitor** — probes each target's real state: an HTTP endpoint (status +
   latency) and/or a container (running state, healthcheck, and live CPU/memory
   off `docker stats`).
2. **Detect** — flags real failures: `down`, `unhealthy`, `timeout`, `http_5xx`,
   `missing`, `high_cpu`/`high_memory` when a target sets a threshold, `slow`
   when a response exceeds the target's own rolling latency baseline, and
   `metric_breach` when a target's PromQL query crosses its threshold.
3. **Recover** — runs a real action chosen from what has worked before: restart,
   recreate (rebuild from the known-good image), rollback, scale (run a replica),
   or quarantine when a target keeps flapping. Every action touches live
   infrastructure through a driver (Docker by default; a Kubernetes driver is
   there for clusters). The result is re-checked before the incident is closed.
4. **Learn** — records every incident with how long recovery took, keeps an
   epsilon-greedy policy of the success rate per `failure|action` (persisted in
   Postgres), and tracks mean-time-to-recovery per failure. Both at
   `/healing/stats`.

A target can be **muted** for a maintenance window (watched but not acted on),
and can declare **dependencies** so the engine heals a dependency first and
defers the dependent until it's back.

A background loop runs every `HEALING_INTERVAL_SECONDS` (default 15). Incidents
fan out to registered webhooks (Slack-shaped payload); each webhook can filter by
minimum severity (`low`/`info`/`warning`/`critical`) and by failure kind, and
repeats of the same incident are suppressed within a dedupe window. The loop's
state, policy and MTTR are scrapeable at `/metrics/prometheus`. Endpoints:
`POST/GET /healing/targets`, `DELETE /healing/targets/{name}`,
`POST /healing/targets/{name}/mute` and `/unmute`,
`GET /healing/targets/{name}/images` and `POST /healing/targets/{name}/rollback`
(redeploy from a chosen image, default one version back),
`POST /healing/run` (one cycle now), `GET /healing/incidents`, `GET /healing/stats`,
`POST/GET /healing/webhooks`, `DELETE /healing/webhooks/{name}`,
`GET /metrics/prometheus`. A target can carry `cpu_threshold`, `mem_threshold`,
`latency_sigma`, `metric_query`/`metric_threshold`, `driver`, `max_replicas`,
`muted` and `depends_on`.

A bundled Prometheus + Grafana stack (scrape config and a provisioned dashboard
live under `observability/`) comes up with
`METRICS_PUBLIC=true docker compose --profile observability up -d` — Prometheus
on `:9090`, Grafana on `:3000`. Targets that detect on a PromQL query read from
this Prometheus by default.

```bash
# register the demo container, kill it, watch the system bring it back
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  localhost:8000/healing/targets -d '{"name":"web","kind":"container","container":"phoenix-target"}'
docker stop phoenix-target
curl -X POST -H "Authorization: Bearer $TOKEN" localhost:8000/healing/run   # -> outcome "recovered"
```

The backend needs the Docker socket (mounted in `docker-compose.yml`) and the
socket's group id via `DOCKER_GID` (find it with `stat -c %g /var/run/docker.sock`).

## Architecture

```
project-phoenix/
├── backend/                 FastAPI service (Python 3.11)
│   ├── main.py              app entrypoint — 32 API routes
│   ├── config.py            settings (pydantic-settings)
│   ├── autonomous_system/   core: orchestrator, memory, self-correction,
│   │                        learning, multi-agent coordination, LLM layer
│   ├── requirements.txt     runtime deps (lean, pinned, verified)
│   ├── requirements-dev.txt dev/test deps
│   └── Dockerfile           multi-stage, non-root image
├── frontend/                Vite + React + TypeScript + shadcn/ui dashboard
├── tests/                   pytest suite (unit + integration)
├── docker-compose.yml       backend + PostgreSQL
└── pytest.ini               canonical test config
```

The LLM reasoning layer talks to a local **Ollama** server
(`http://localhost:11434`) over HTTP and degrades gracefully (short timeout) if
one isn't running — no GPU or paid API key is required to start the service.

## Quick start

### With Docker (recommended)

```bash
docker compose up -d --build
```

This builds the backend image and starts it with PostgreSQL. The backend
becomes healthy within a few seconds:

```bash
curl http://localhost:8000/health      # -> {"status": "healthy", ...}
open http://localhost:8000/docs         # interactive OpenAPI docs
```

Stop it with `docker compose down` (add `-v` to drop the database volume).

### Local development

Backend:

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r backend/requirements-dev.txt
# A running PostgreSQL is required; point the app at it:
export DATABASE_URL=postgresql://phoenix:phoenix@localhost:5432/phoenix
cd backend && uvicorn main:app --reload
```

Frontend:

```bash
cd frontend
npm install
npm run dev        # http://localhost:5173
```

## Configuration

Settings come from environment variables (see [`.env.example`](.env.example)).
The ones that matter most:

| Variable | Purpose | Default |
|---|---|---|
| `DATABASE_URL` | PostgreSQL connection URL | built from `POSTGRES_*` / localhost |
| `REQUIRE_AUTH` | enforce bearer-token auth on protected endpoints | `true` |
| `SECRET_KEY` / `PHOENIX_SECRET_KEY` | JWT signing key — **set a stable value in any real deployment** | random per process (dev only) |
| `ADMIN_USERNAME` / `ADMIN_PASSWORD` | bootstrap admin account created on first start | `admin` / `admin_password` |
| `CORS_ORIGINS` | comma-separated allowed origins | `http://localhost:5173` |
| `OLLAMA_HOST` | Ollama server for the LLM layer | `http://localhost:11434` |

### Authenticating

```bash
# Log in to get a bearer token, then call protected endpoints with it:
TOKEN=$(curl -s -X POST "http://localhost:8000/auth/login?username=admin&password=admin_password" | python3 -c "import sys,json;print(json.load(sys.stdin)['token'])")
curl -H "Authorization: Bearer $TOKEN" http://localhost:8000/agents
```

Public endpoints (`/health`, `/status`, `/docs`, `/auth/login`, `/auth/token`)
need no token; everything else returns `401` without a valid one and `403`
when the token's role lacks the required permission.

## Testing

```bash
pip install -r backend/requirements-dev.txt

# Fast unit tests (no external services) — ~3,180 cases, all green:
pytest tests/test_parametrized_*.py -q

# Full suite, including integration tests, needs Docker (they spin up
# PostgreSQL/Redis via testcontainers) and, for some, a running Ollama:
pytest
```

The suite has **495 test functions** (≈3,365 parametrized cases). The unit
subset above runs anywhere; the remaining integration tests require live
infrastructure. CI (`.github/workflows/ci.yml`) runs the unit tests, a backend
import smoke test, the frontend build, and a `docker compose` health check on
every push.

## Limitations

Known gaps, stated plainly so they can be prioritised:

- **Kubernetes driver is unexercised.** The Docker driver is the real, tested
  path. The Kubernetes driver is real code against the official client but only
  activates where a cluster actually resolves; it hasn't been run against a live
  cluster here, so treat it as untested.
- **Agent state isn't fully persisted.** Agents, memories, corrections and token
  revocations now survive a restart (they're written to Postgres and reloaded on
  startup), but an agent comes back `idle` — its in-flight runtime state isn't
  restored.
- **Metric detection covers Docker stats and Prometheus.** Thresholds read
  container CPU/memory from `docker stats`, and a target can detect on a PromQL
  query against a Prometheus scraper; cloud-provider metric APIs aren't wired in.
- **Test depth varies.** The API flows (auth, agent lifecycle, memory CRUD,
  corrections, user management, rate limiting) and the healing decision logic
  (policy, candidate filtering, metrics exposition) have real tests; some of the
  older subsystems still lean on the large parametrized unit suite.

## License

See repository settings. Historical documents and superseded code are preserved
under `.archive/` (not part of the build).
