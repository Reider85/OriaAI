<div align="center">

# OriaAI

**Production-grade AI agents you can actually trust — cancellable, auditable, and grounded in your documents.**

LangGraph agent orchestration · Hybrid RAG (BM25 + vector + rerankers) · PII-aware dual-stream logging · Multi-provider LLMs · Full local stack in one command

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](./LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-3776AB.svg?logo=python&logoColor=white)](https://www.python.org/downloads/)
[![Tests: 194 passing](https://img.shields.io/badge/tests-194%20passing-brightgreen.svg)](docs/README.md#testing)
[![Latest Release](https://img.shields.io/github/v/release/Reider85/OriaAI?include_prereleases&sort=semver)](https://github.com/Reider85/OriaAI/releases)
[![PostgreSQL 16](https://img.shields.io/badge/PostgreSQL-16-336791.svg?logo=postgresql&logoColor=white)](https://www.postgresql.org/)
[![Infra: Redis | MinIO | Vault](https://img.shields.io/badge/infra-Redis%20%7C%20MinIO%20%7C%20Vault-red.svg)](docs/README.md#what-is-running-after-start)
[![Code style: ruff](https://img.shields.io/badge/code%20style-ruff-000000.svg)](https://docs.astral.sh/ruff/)
[![Type check: mypy](https://img.shields.io/badge/types-mypy-2.7.0+-blue.svg)](http://mypy-lang.org/)

![OriaAI demo](assets/demo.gif)

[Website](https://reider85.github.io/OriaAI/) · [Quick start](#quick-start) · [Full documentation](docs/README.md) · [Environment variables](ENV.md) · [Contributing](CONTRIBUTING.md)

</div>

---

## Why OriaAI?

Most LLM demos fall apart the moment you need reliability in production. OriaAI is built for the hard parts:

- **Stop a runaway agent in milliseconds.** Redis pub/sub cancellation transport, an HTTP cancel endpoint, and a UI Stop button — plus auto-cancel when the user closes the tab.
- **Agents that don't loop forever.** State-delta cycle detection flags repetitive iterations before they burn your budget.
- **Answers grounded in your documents.** Hybrid retrieval (BM25 + vector fusion), BGE/Cohere rerankers, a facts cache that cuts RAG context by 60–80%, and a semantic answer cache.
- **Privacy and auditability by default.** PII detection (Microsoft Presidio), dual-stream logging: PII-masked operational logs and AES-256-GCM encrypted forensic traces via HashiCorp Vault.
- **Any LLM provider.** OpenAI, Anthropic, Ollama (fully local), any OpenAI-compatible endpoint, and Zhipu AI `glm-4.5` — plus a cost-aware router with budget guard and circuit breaker.
- **A real production stack, locally.** Redis, PostgreSQL 16 (pgvector + full-text search), MinIO, Vault, Prometheus, and Grafana — all started with one command.
- **Quality you can measure.** 194 automated tests, RAG A/B evaluation framework, and nightly pipelines with real APIs.

## Quick start

**Windows (one command):**

```powershell
git clone https://github.com/Reider85/OriaAI.git
cd OriaAI
powershell -ExecutionPolicy Bypass -File scripts\start.ps1
```

The script prepares `.env`, starts Docker Desktop, brings up the whole infrastructure stack, waits for health checks, and launches the UI at **http://127.0.0.1:8501**.

**Linux / macOS (manual):**

```bash
git clone https://github.com/Reider85/OriaAI.git
cd OriaAI
cp .env.example .env      # then set OPENAI_API_KEY / TAVILY_API_KEY
docker compose up -d      # full stack, including the agent service
pip install -e ".[dev]"
streamlit run src/llm_client/ui/app.py
```

**Stop everything:**

```powershell
powershell -ExecutionPolicy Bypass -File scripts\stop.ps1   # or: docker compose down
```

See the [full guide](docs/README.md#starting-the-project) for start script options, what runs on which port, and how stopping preserves your data.

## Highlights

| Area | What you get |
|---|---|
| Agent orchestration | LangGraph agents with MCP-style tool orchestration, cancellation, cycle detection, SSE tool events |
| Retrieval | Hybrid RAG: PostgreSQL 16 full-text (tsvector + GIN + pg_trgm) fused with vector search, BGE-reranker-base (278M) or Cohere, hybrid query < 50 ms on 10k documents |
| Caching | Redis semantic answer cache (similarity 0.92) + PostgreSQL facts cache (60–80% smaller RAG context) |
| Security | PII detection & masking, encrypted forensic stream (AES-256-GCM via Vault transit), S3 access-log auditing with Slack alerts |
| Durability | Composite Redis + PostgreSQL checkpointer — checkpoints survive Redis eviction and restarts (p99 < 5 ms) |
| Observability | Prometheus metrics, Grafana dashboards, architecture-ideality exporter |
| Providers | OpenAI · Anthropic · Ollama · any OpenAI-compatible endpoint · Zhipu AI `glm-4.5` · cost-aware router |

## Documentation

| Doc | What's inside |
|---|---|
| [Full documentation](docs/README.md) | Capabilities, architecture, **starting & stopping the project**, configuration, API, troubleshooting, FAQ |
| [ENV.md](ENV.md) | Every environment variable with defaults and descriptions |
| [Corporate RAG, evaluation & agent scenarios](analytics/README.md) | Corporate corpus onboarding, hybrid retrieval tuning, evaluation/A-B framework, agent and tool scenarios, operational limits |
| [CONTRIBUTING.md](CONTRIBUTING.md) | How to contribute: branching, commits, CI requirements |
| [ORYA_PROXY_CONFIG.md](ORYA_PROXY_CONFIG.md) | Optional HTTPS proxy configuration for the ZAI provider |
| [docs/](docs/) | Architecture Decision Records (ADR pilots and migration plans) |

## Project status

Three delivered milestones (core infrastructure & security, ML & search, eviction policy & semantic cache), 194 tests green, nightly staging pipelines. Next: multi-tenant isolation, RBAC, semantic cache rollout, TLS, managed KMS — see the [roadmap](docs/README.md#roadmap).

## Releases

Every push to `main` publishes a dated, commit-tagged GitHub Release (`vYYYY.MM.DD-<short-sha>`). See [all releases](https://github.com/Reider85/OriaAI/releases).

![Latest Release](https://img.shields.io/github/v/release/Reider85/OriaAI?include_prereleases&sort=semver)

## Star history

If OriaAI saves you time building a reliable agent platform, please give it a star — it helps others find the project.

## License

Apache License 2.0 — see [LICENSE](./LICENSE).
