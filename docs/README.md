# OriaAI — Full Documentation

> This is the complete guide to OriaAI: what it does, how to run it, how to configure it, and how to troubleshoot it. For a one-page overview see the [root README](../README.md).

**Contents:**

- [What is OriaAI](#what-is-oriaai)
- [Who it is for](#who-it-is-for)
- [Demo](#demo)
- [What you get](#what-you-get)
- [Requirements](#requirements)
- [Getting started](#getting-started)
- [Starting the project](#starting-the-project)
- [What is running after start](#what-is-running-after-start)
- [Stopping the project](#stopping-the-project)
- [Health checks and smoke tests](#health-checks-and-smoke-tests)
- [Configuration](#configuration)
- [Using OriaAI](#using-oriaai)
- [Architecture](#architecture)
- [Where your data lives](#where-your-data-lives)
- [Performance at a glance](#performance-at-a-glance)
- [Testing](#testing)
- [CI/CD pipelines](#cicd-pipelines)
- [Troubleshooting](#troubleshooting)
- [FAQ](#faq)
- [Design decisions (ADRs)](#design-decisions-adrs)
- [Project structure](#project-structure)
- [Roadmap](#roadmap)
- [Contributing](#contributing)
- [License](#license)

---

## What is OriaAI

OriaAI is a Python 3.11+ platform for building **AI agents that are safe to run in real environments**. It combines:

- a **LangGraph agent service** (FastAPI) with tool orchestration and streaming,
- a **hybrid RAG pipeline** over your own documents (PostgreSQL full-text + vector search + ML rerankers),
- **privacy and audit infrastructure** — PII detection, dual-stream logging, encryption via HashiCorp Vault,
- a **complete local infrastructure stack** (Redis, PostgreSQL 16, MinIO, Vault, Prometheus, Grafana) that mirrors staging,
- a **Streamlit web UI** for chatting with agents, ingesting documents, and watching tool events stream in.

Everything is environment-driven and validated at startup, so the same project runs in dev (no Vault needed), staging, and production (fail-fast on insecure combinations).

## Who it is for

- **Teams building agent features** who need cancellation, audit trails, and PII compliance — not just a chat demo.
- **Engineers evaluating RAG quality** — OriaAI ships an A/B evaluation framework with objective pass criteria (recall@5, latency).
- **Anyone who wants a production-shaped local environment**: the docker-compose stack is the same topology used in staging.

## Demo

![OriaAI demo](../assets/demo.gif)

## What you get

### Agents you can stop — instantly

Long-running agents are cancelled through a Redis pub/sub transport (DB 0) in milliseconds: an HTTP endpoint `POST /sessions/{id}/cancel`, a Stop button in the UI, and **auto-cancel when the user closes the browser tab** (via `navigator.sendBeacon`). Every cancellation is logged — masked in the operational stream, with the full trace in the forensic stream.

### Agents that don't run in circles

State-delta cycle detection compares consecutive agent iterations; when two iterations are ~95% similar, the run is flagged (`cycle_detected`) instead of silently burning tokens. Tune it with `CYCLE_DETECTION_ENABLED` / `CYCLE_DETECTION_THRESHOLD`.

### Answers grounded in your documents

The RAG pipeline retrieves → reranks → answers:

- **Hybrid retrieval**: PostgreSQL 16 full-text search (`tsvector` + GIN indexes + `pg_trgm` fuzzy matching) fused with vector search (Chroma or pgvector).
- **ML reranking**: BGE-reranker-base (278M parameters, runs on CPU) or Cohere, with a configurable fallback chain.
- **Facts cache**: compact facts extracted at indexing time shrink RAG context by 60–80%.
- **Semantic answer cache**: near-duplicate questions hit a Redis cache (similarity threshold 0.92) without an LLM call.
- **Measured quality**: A/B tests must show `recall@5` improvement ≥ 15% with < 100 ms overhead for a retrieval change to pass.

### Privacy and auditability by default

- **PII detection** (Microsoft Presidio + spaCy, plus custom `EMP-\d{6}` / `PRJ-[A-Z]{3}-\d{4}` patterns) masks personal data in operational logs and scores every stored message.
- **Dual-stream logging**: an operational stream (PII-masked, 30-day retention) for day-to-day debugging, and a forensic stream (AES-256-GCM encrypted via Vault transit, 90+ day retention in a dedicated bucket) for incident investigation.
- **S3 access auditing**: access logs are polled and streamed to the forensic sink; any requester outside the allow-list triggers a Slack alert.

### Any LLM provider

`LLM_PROVIDER` switches between OpenAI, Anthropic, Ollama (fully local), any OpenAI-compatible endpoint (`CUSTOM-OPENAI`), and Zhipu AI (`glm-4.5`). A cost-aware router can split traffic across models with a monthly budget, an 80% cost-guard auto-switch, a circuit breaker, and shadow-mode logging for safe rollout. See [ENV.md](../ENV.md#llm-providers).

### Durability under memory pressure

Redis runs with a global `allkeys-lru` eviction policy — and that's safe: agent checkpoints live in a composite Redis + PostgreSQL checkpointer. If Redis evicts a checkpoint, it is transparently recovered from PostgreSQL (read-through). Nightly benchmarks keep checkpoint latency at p99 < 5 ms over 1000 samples.

### A full stack, one command

Redis, PostgreSQL 16 (pgvector, full-text search), MinIO (S3-compatible storage with lifecycle rules), Vault, Prometheus, Grafana, and the agent service itself — all started and health-checked by one script, with dashboards and metrics ready.

### Measurable quality

194 automated tests (122 unit + 16 integration + 56 staging-load) pass in ~65 seconds on a laptop, plus nightly pipelines that exercise real APIs and full staging load.

## Requirements

| Requirement | Notes |
|---|---|
| OS | Windows 10/11 for the one-command start script; Linux/macOS work via the manual steps |
| Docker | Docker Desktop (Windows) or Docker Engine + Compose v2 |
| Python | 3.11+ (the start script auto-detects `.venv`, the `py` launcher, or PATH) |
| Disk | ~600 MB for the BGE reranker model; ~2.2 GB more if embeddings fall back to the local `bge-m3` model |
| API keys | `OPENAI_API_KEY` for the default provider; `TAVILY_API_KEY` if the `web_search` tool is enabled (it is by default). Both are optional if you switch providers / disable the tool — see [ENV.md](../ENV.md) |
| Ports | 5434, 6380, 8000, 8200, 9000, 9001, 9090, 9101, 3000, 8501 free on localhost (most are configurable in `.env`) |

## Getting started

```bash
git clone https://github.com/Reider85/OriaAI.git
cd OriaAI
cp .env.example .env
# Edit .env: at minimum set OPENAI_API_KEY (or switch LLM_PROVIDER)
# and TAVILY_API_KEY (or remove web_search from TOOLS_ENABLED).
```

All variables are documented in [ENV.md](../ENV.md).

## Starting the project

There are two ways to start: the **all-in-one start script** (Windows PowerShell) or **manual steps** (any OS).

### Option A — one command (Windows)

```powershell
powershell -ExecutionPolicy Bypass -File scripts\start.ps1
```

That's it. The script:

1. Creates `.env` from `.env.example` if it doesn't exist yet.
2. Finds a Python 3.11+ interpreter (`.venv`, `py` launcher, or PATH) and verifies UI dependencies.
3. Downloads the BGE reranker model (~600 MB, one-time) if it's missing and selected; downloads the local embedding model (~2.2 GB) only when no cloud embedding key is available.
4. Validates that `TAVILY_API_KEY` is set when `web_search` is enabled.
5. Starts Docker Desktop if it isn't running, and checks that all host ports are free (with a clear error naming the conflicting process/container).
6. Runs `docker compose up -d` — Redis, PostgreSQL, MinIO (+ bucket/lifecycle init), Vault (+ transit key init), Prometheus, Grafana, the metrics exporter, and the agent service (which applies database migrations on boot).
7. Waits for every service to pass its health check (with retry logic for Postgres crash recovery, which can take > 120 s after an unclean shutdown).
8. Verifies the Redis checkpoint WAL (DB 1) and warns if `maxmemory-policy` deviates from `allkeys-lru`.
9. Waits for the agent service `GET /health`, then starts the Streamlit UI.

**Start script parameters:**

| Parameter | Default | Description |
|---|---|---|
| `-Port <int>` | `8501` | Port for the Streamlit UI. |
| `-StartupTimeoutSeconds <int>` | `900` | How long to wait for Docker / infrastructure readiness. |
| `-SkipModelDownload` | off | Skip the model download checks (fastest start if models are already in place). |

**First start is slow by design:** the agent-service container runs `pip install -e .` on boot (results are cached in a Docker volume, so subsequent starts are much faster), and models are downloaded once.

**UI logs and PID** are written to `scripts/.runtime/` (`streamlit.stdout.log`, `streamlit.stderr.log`, `streamlit.pid`).

### Option B — manual start (Linux / macOS / any OS)

```bash
# 1. Environment
cp .env.example .env      # edit as above

# 2. Infrastructure + agent service (applies migrations, then runs the API)
docker compose up -d

# 3. Python environment for the UI and tooling
pip install -e ".[dev]"   # add ".[rerank]" and/or ".[vector]" if needed

# 4. Optional models
python scripts/download_bge_reranker.py        # ~600 MB, for BGE reranking
python -m spacy download en_core_web_md         # for PII detection

# 5. Streamlit UI
streamlit run src/llm_client/ui/app.py
```

Useful variants:

```bash
docker compose up -d redis minio vault postgres   # only part of the stack
docker compose logs -f agent-service              # follow the agent service logs
python -m llm_client.agent                        # run the agent service locally (dev)
```

## What is running after start

| Service | URL / port | What it is |
|---|---|---|
| **Streamlit UI** | http://localhost:8501 | Chat with agents, ingest documents, watch tool events |
| **Agent service (FastAPI)** | http://localhost:8000 | LangGraph agent API, SSE tool events, document ingestion, `/health` |
| **PostgreSQL 16** | localhost:5434 (`llm_client` db) | Documents, full-text search, pgvector, checkpoints, facts |
| **Redis 7** | localhost:6380 | DB 0 pub/sub cancel · DB 1 checkpoint WAL · DB 2 semantic cache |
| **MinIO** | http://localhost:9000 (API) · http://localhost:9001 (console) | S3-compatible storage: `llm-client-files` (30-day), `llm-client-forensic` (90-day) |
| **Vault** | http://localhost:8200 | Dev-mode Vault; transit key `forensic-aes256-gcm` (root token `root`) |
| **Prometheus** | http://localhost:9090 | Metrics (220-day retention) |
| **Grafana** | http://localhost:3000 | Dashboards and alerting (`admin` / `admin` by default) |
| **Ideality exporter** | http://localhost:9101/metrics | Architecture-ideality metrics |

Ports are localhost-bound and configurable (`PROMETHEUS_PORT`, `GRAFANA_PORT`, `AGENT_SERVICE_HOST_PORT` — see [ENV.md](../ENV.md)).

## Stopping the project

### One command (Windows)

```powershell
powershell -ExecutionPolicy Bypass -File scripts\stop.ps1
```

The script:

1. Stops the Streamlit UI — by PID file first, then by discovering any leftover UI processes; each gets up to 10 seconds to exit before force-kill.
2. Runs `docker compose down --remove-orphans` for the whole stack (agent service, PostgreSQL, Redis, MinIO, Vault, Prometheus, Grafana, exporter).
3. **Preserves all persistent volumes** — your documents, chat history, checkpoints, and MinIO objects survive the stop.

### Manual stop (any OS)

```bash
# Stop the UI: Ctrl+C in its terminal (or kill the process)

# Stop the infrastructure (data preserved)
docker compose down

# Stop everything AND wipe all data (documents, chats, checkpoints, objects)
# docker compose down -v   # destructive — volumes are deleted
```

Individual services can be paused without touching the rest:

```bash
docker compose stop grafana prometheus   # stop monitoring only
docker compose start grafana prometheus  # bring it back
```

## Health checks and smoke tests

```bash
# Agent service
curl http://localhost:8000/health

# Redis pub/sub round-trip
docker compose exec redis redis-cli ping                              # → PONG
docker compose exec redis redis-cli -n 1 INFO persistence | grep aof_enabled   # → 1

# MinIO buckets
docker compose exec minio mc ls local/                                # → llm-client-files/  llm-client-forensic/

# Vault
docker compose exec vault vault status                                # → Initialized: true, Sealed: false

# PostgreSQL full-text search
docker compose exec postgres psql -U postgres -d llm_client -c \
  "EXPLAIN ANALYZE SELECT * FROM documents
   WHERE search_vector @@ websearch_to_tsquery('english', 'hello world')
   ORDER BY ts_rank(search_vector, websearch_to_tsquery('english', 'hello world')) DESC
   LIMIT 10;"                                                         # → Bitmap Index Scan on idx_documents_search_vector
```

## Configuration

All configuration is environment-driven via `.env`. **Every variable — with its default and a full description — is documented in [ENV.md](../ENV.md).**

The short version:

- **Who answers**: `LLM_PROVIDER` + provider keys ([LLM providers](../ENV.md#llm-providers)).
- **What runs locally vs in the cloud**: `EMBEDDING_PROVIDER` (falls back to a local model without a cloud key), `VECTOR_STORE_KIND`, `RERANKER_DEFAULT`.
- **What is logged and how safely**: `FORENSIC_STREAM_ENABLED`, `OPERATIONAL_LOG_SINK`, `PII_DETECTOR_ENABLED`.
- **Where files live**: `S3_ENDPOINT`, `S3_BUCKET`, `S3_FORENSIC_BUCKET`.
- **Ports**: `AGENT_SERVICE_HOST_PORT`, `PROMETHEUS_PORT`, `GRAFANA_PORT`.

Startup is **fail-fast** on insecure combinations — e.g. `ENVIRONMENT=prod` with `FORENSIC_STREAM_ENABLED=false` is rejected, and access-log ingestion requires the forensic stream. The full list of rules is in [ENV.md → Validation rules](../ENV.md#validation-rules).

> **Dev vs prod defaults.** In dev (`ENVIRONMENT=dev`), the forensic stream and Vault dependency are off, and the compose agent-service container runs with `PII_DETECTOR_ENABLED=false` and `KMS_PROVIDER=local`. Production flips these on and validates them.

## Using OriaAI

### Web UI

Open http://localhost:8501. The UI streams answers and tool events as they happen (SSE), shows a PII badge per message, cancels the run when you press Stop or close the tab, and lets you manage documents.

### HTTP API

| Endpoint | Purpose |
|---|---|
| `GET /health` | Liveness/readiness of the agent service |
| `POST /sessions/{id}/cancel` | Cancel a running agent session |
| `POST /documents` | Ingest a document; returns `{document_id, status: "indexed"|"partial", bm25_indexed, vector_indexed}` (auth disabled in dev only) |
| `DELETE /documents/{id}` | Remove a document and its indexes |
| SSE tool events | Live stream of tool invocations during a run |

### Agent tools

Enabled via `TOOLS_ENABLED` (default all three):

- **`rag_query`** — answer from your ingested documents (hybrid retrieval + reranking).
- **`web_search`** — Tavily web search (needs `TAVILY_API_KEY`).
- **`file_export`** — export results as files to S3 storage.

The same tools can be exposed over MCP (`MCP_SERVER_ENABLED=true`, SSE transport preview).

## Architecture

```
                ┌─────────────────────────────────────────────────────────┐
                │                     Streamlit UI (:8501)                 │
                │   auto_cancel.py  ·  inject_auto_cancel()  ·  Stop btn   │
                └────────────────────────────────────┬────────────────────┘
                                                     │  HTTP / SSE
                                                     ▼
                ┌─────────────────────────────────────────────────────────┐
                │              FastAPI Agent Service (:8000)               │
                │   POST /sessions/{id}/cancel   ·   POST /documents       │
                │   SSE tool events              ·   DELETE /documents/{id} │
                └────────────┬───────────────────────────────────┬────────┘
                             │                                    │
              ┌──────────────▼──────────────┐     ┌───────────────▼──────────────┐
              │   LangGraph Agent + cycle    │     │       RAG Pipeline           │
              │   detection (state-delta)    │     │  retrieve → rerank → answer  │
              │   orchestration · MCP        │     │   BGE / Cohere / hybrid      │
              └──────────────┬──────────────┘     └───────────────┬──────────────┘
                             │                                     │
        ┌────────────────────┼─────────────────────┬───────────────┼──────────────┐
        ▼                    ▼                     ▼               ▼              ▼
  ┌──────────┐      ┌───────────────┐     ┌───────────────┐  ┌──────────┐  ┌───────────┐
  │  Redis   │      │     MinIO     │     │    Vault      │  │PostgreSQL│  │  LLM      │
  │ DB0 pub  │      │   S3 buckets  │     │   transit     │  │  16 +    │  │ Providers │
  │ DB1 WAL  │      │ files/forensic │     │ AES-256-GCM   │  │ pgvector │  │ OpenAI /  │
  │ allkeys- │      │  lifecycle:   │     │               │  │ tsvector │  │ Anthropic │
  │   lru    │      │  30d / 90d    │     │               │  │  + GIN   │  │ ZAI / ... │
  └──────────┘      └───────────────┘     └───────────────┘  └──────────┘  └───────────┘
        │                                                                          │
        └─────────────── composite checkpointer read-through ─────────────────────┘
                                (Redis evicts → PG recovers)
```

**In words:** the user talks to the Streamlit UI, which calls the FastAPI agent service. The service runs a LangGraph agent (with cycle detection and MCP-style tool orchestration). Tool calls may hit the RAG pipeline (PostgreSQL full-text + vector search, reranked by BGE/Cohere), the web (Tavily), or file storage (S3/MinIO). Every keystroke of telemetry is split into two log streams — masked operational logs and Vault-encrypted forensic logs. Redis serves three isolated databases (cancel pub/sub, checkpoint WAL, semantic cache); if eviction drops a checkpoint, the composite checkpointer recovers it from PostgreSQL.

## Where your data lives

| Store | Content | Retention |
|---|---|---|
| PostgreSQL (`llm_client`) | Documents, full-text index (tsvector + GIN), pgvector embeddings, extracted facts, messages with `pii_score`, checkpoints | Until deleted |
| Redis DB 0 / 1 / 2 | Cancel pub/sub · checkpoint WAL (TTL 86400s) · semantic cache (TTL 86400s, max 10 000 entries) | Evictable (`allkeys-lru`), recoverable from PG |
| MinIO `llm-client-files` | Operational files, exports | 30-day lifecycle rule |
| MinIO `llm-client-forensic` | Encrypted forensic traces (AES-256-GCM via Vault transit) | 90-day lifecycle rule |
| Prometheus | Metrics | 220 days |

## Performance at a glance

| Metric | Value | Context |
|---|---|---|
| Full test suite | 194 tests in ~65 s | dev laptop |
| Hybrid search query | < 50 ms | 10 000 documents on staging |
| Checkpoint latency | p99 < 2 ms | 1000 samples, nightly benchmark |
| BGE reranker | ~150 ms CPU / ~30 ms GPU | 20 chunks per query |
| Facts cache context reduction | 60–80% | vs raw document RAG context |

## Testing

```bash
pytest tests -v                 # full suite (194 tests)
pytest tests -m unit -v         # unit only
pytest tests -m integration -v  # requires the docker-compose stack running
pytest tests -m staging_load -v # staging load tests
pytest tests -m eval -v         # RAG A/B evaluation framework
```

Markers: `unit`, `integration`, `staging_load`, `eval`. S3 is mocked with `moto[s3]` in unit tests; `InMemoryFileStorage` is the canonical test double for file storage.

## CI/CD pipelines

- **PR pipelines** (`phase1-ci.yml`, `phase2-ci.yml`) — lint (ruff), typecheck (mypy), unit tests with coverage, integration tests against the compose stack, quick benchmarks. External APIs are **mocked**.
- **Nightly pipelines** (`phase1-nightly.yml`, `phase2-nightly.yml`, `phase3-nightly.yml`, `checkpoint-nightly.yml`) — staging load (1000 samples), PII audit, reranker and hybrid-RAG A/B tests with **real** Tavily/Cohere/OpenAI keys, SSE flow, semantic-cache integration tests.
- **Local mirroring**: `make ci-local-quick`, `make ci-local-staging`, `make ci-local-integration-staging` (or the `.ps1` equivalents in `scripts/`) reproduce the pipelines on your machine.

Required GitHub secrets for nightly jobs: `STAGING_TAVILY_API_KEY`, `COHERE_API_KEY`, `OPENAI_API_KEY`, `SLACK_WEBHOOK_URL`.

## Troubleshooting

| Symptom | Fix |
|---|---|
| Start script aborts: "Host ports are already in use" | The message names the conflicting process/container. Stop it, or override the port in `.env` (e.g. `GRAFANA_PORT`). |
| Postgres takes very long to start | Crash recovery after an unclean Docker shutdown can take > 120 s — the start script waits and retries automatically. |
| Agent service not ready within timeout | First start runs `pip install` inside the container (slow); check `docker compose logs agent-service`. |
| `minio-init` fails with `Connection refused` | Wait for MinIO to become `healthy` (`docker compose ps`) — the init container depends on it. |
| `vault-init` reports "path is already in use" | It's idempotent — re-running is safe. |
| Vault "unknown key type aes256-gcm" | Use `type=aes256-gcm96` (current Vault naming). |
| MinIO image pull denied | Docker Hub minio repos were removed; this repo uses `bitnamilegacy/minio` (bundles `mc`, data dir `/bitnami/minio/data`). |
| Redis doesn't answer `PONG` | `docker compose logs redis` — check for `maxmemory` warnings. |
| Port `6379` already in use | This repo maps Redis to `6380:6379` on purpose; keep `REDIS_URL` in sync if you change it. |
| MinIO Console returns 403 | Verify `MINIO_ROOT_USER` / `MINIO_ROOT_PASSWORD` in `.env`. |
| `pytest` not recognized in PowerShell | Activate the venv (`.\.venv\Scripts\Activate.ps1`) or run `.\.venv\Scripts\python.exe -m pytest tests -v`. If activation is blocked: `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`. |
| `mc cp C:\...` fails inside the MinIO container | Windows paths don't exist in the container; `docker cp` the file in first, then `mc cp` from `/tmp/`. |

## FAQ

**Do I need API keys to try it?**
For the default configuration you need `OPENAI_API_KEY` (chat) and `TAVILY_API_KEY` (web search). Alternatives: switch to `LLM_PROVIDER=ollama` for a fully local LLM, remove `web_search` from `TOOLS_ENABLED`, and embeddings fall back to the local `bge-m3` model automatically when no cloud key is present.

**Can I run without Docker?**
No — Redis, PostgreSQL, MinIO and Vault are integral parts of the stack, and MinIO is mandatory for file storage (there is deliberately no local-filesystem backend).

**Is my data sent anywhere?**
Operational logs are PII-masked before leaving the process; forensic logs are AES-256-GCM encrypted via Vault before being written to S3. In dev, the forensic stream is off entirely. Which LLM provider sees your prompts is your choice (`LLM_PROVIDER`).

**How do I switch LLM provider?**
Set `LLM_PROVIDER` (`openai` / `anthropic` / `ollama` / `custom-openai` / `zai`) and the matching key/model variables — see [ENV.md → LLM providers](../ENV.md#llm-providers).

**Where are the UI logs?**
`scripts/.runtime/streamlit.stdout.log` and `streamlit.stderr.log` (PID in `streamlit.pid`).

**Will stopping delete my data?**
No. `scripts/stop.ps1` and `docker compose down` keep all volumes. Only `docker compose down -v` wipes data.

## Design decisions (ADRs)

Key architecture decisions are recorded as ADRs:

| ADR | Topic |
|---|---|
| ADR-008 | S3-compatible storage as the single file backend |
| ADR-010 | Redis DB 1 as the checkpoint WAL |
| ADR-011 | Global `allkeys-lru` eviction + composite checkpointer recovery |
| ADR-013 | Cancellation over Redis pub/sub |
| ADR-014 | Forensic bucket retention (90-day ILM) and dual-stream logging |
| ADR-015 / ADR-016 | Pilots: cost-aware router, tool-capability adapter — see [adr_015_pilot.md](adr_015_pilot.md), [adr_016_pilot.md](adr_016_pilot.md), [migration plan](migration_adr_005_to_015.md) |
| ADR-017 | BGE reranker in the RAG pipeline |
| ADR-020 | Document ingestion API |

## Project structure

```
OriaAI/
├── .github/workflows/   # CI: PR + nightly pipelines per phase
├── analytics/           # Architecture notes (eviction policy, ADR-011)
├── config/              # Runtime configuration templates (model costs, capabilities)
├── datasets/rag_eval/   # RAG evaluation datasets (recall@5 A/B tests)
├── docs/                # ADRs (this guide also lives here)
├── migrations/          # SQL migrations (tsvector schema, PII score, …)
├── ops/                 # Prometheus / Grafana / Vault provisioning, operational SQL
├── redis/               # Redis config (AOF persistence)
├── scripts/             # start.ps1, stop.ps1, model downloads, CI mirrors, A/B tests
├── src/llm_client/
│   ├── agent/           # LangGraph logic + cycle detection
│   ├── api.py           # FastAPI endpoints
│   ├── config.py        # Pydantic settings, fail-fast validation
│   ├── mcp/             # MCP-style orchestration primitives
│   ├── observability/   # S3 access-log ingestor, metrics
│   ├── rag/             # Hybrid RAG, BM25 index builder, rerankers
│   ├── security/        # PII detector, KMS key provider
│   ├── storage/         # S3-compatible storage
│   ├── transport/       # Cancellation token / publisher / subscriber
│   └── ui/              # Streamlit app + auto-cancel
├── tests/               # unit / integration / staging_load
├── .env.example         # Environment template (see ENV.md)
├── docker-compose.yml   # Full stack
└── pyproject.toml       # hatchling build, dependencies, optional extras
```

## Roadmap

- **Next**: multi-tenant isolation, RBAC on the ingestion API, semantic cache production rollout.
- **Later**: TLS for all internal traffic, managed KMS migration (AWS/GCP/Azure via the `KMS_PROVIDER` abstraction), production hardening.

## Contributing

Please read [CONTRIBUTING.md](../CONTRIBUTING.md) before opening an issue or pull request. The short version: trunk-based branching, Conventional Commits, ruff + mypy must pass, all tests in the affected area must be green, and new features ship with tests.

## License

Apache License 2.0 — see [LICENSE](../LICENSE).
