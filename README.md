<div align="center">

# OriaAI

### Production-grade LLM client

**LangGraph agent orchestration · Hybrid RAG · PII-aware dual-stream logging · S3-compatible forensic storage**

Built for enterprise workloads where auditability, cancellation, and retrieval quality are first-class concerns.

<br>

![OriaAI 30-second demo](docs/assets/demo.svg)

*30-second demo: stack up → 194 tests green → agent SSE stream with tool events and RAG citations → cancel plane → done.*

<br>

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](./LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-3776AB.svg?logo=python&logoColor=white)](https://www.python.org/downloads/)
[![Tests: 194 passing](https://img.shields.io/badge/tests-194%20passing-brightgreen.svg)](./analytics/README.md#testing)
[![Phase: MVP | ALPHA | BETA](https://img.shields.io/badge/phase-MVP%20%7C%20ALPHA%20%7C%20BETA-orange.svg)](./analytics/README.md#roadmap--phases)
[![DB: PostgreSQL 16](https://img.shields.io/badge/PostgreSQL-16-336791.svg?logo=postgresql&logoColor=white)](https://www.postgresql.org/)
[![Infra: Redis | MinIO | Vault](https://img.shields.io/badge/infra-Redis%20%7C%20MinIO%20%7C%20Vault-red.svg)](./analytics/README.md#services--ports)

</div>

---

## What you get

| | |
|---|---|
| **Cancel as a first-class primitive** | `POST /sessions/{id}/cancel` → Redis pub/sub → `CancellationToken` between LangGraph nodes; in-flight interruption, partial answer in < 200 ms, auto-cancel on tab close |
| **Hybrid RAG that actually ranks** | BM25 (tsvector + GIN, `pg_trgm`) + dense vectors fused by RRF (k=60), re-ranked by BGE-reranker-base, with a 3-tier semantic answer cache and `documents_facts` |
| **Logging you can audit** | Dual-stream: operational (PII-masked via Presidio, 30-day) vs forensic (AES-256-GCM via Vault transit, 90-day, dedicated S3 bucket) |
| **Cost & reliability control** | LLM cost router with shadow mode, cost guard at 80% budget, circuit breaker on error-rate gauge (ADR-015) |
| **Tool calling your way** | NATIVE / REACT / HYBRID adapter driven by a capability matrix (ADR-016), MCP Server preview (`/mcp/tools`, `/mcp/call`) |
| **Multi-provider LLMs** | OpenAI, Anthropic, CUSTOM-OPENAI (any OpenAI-compatible endpoint), ZAI `glm-4.5` |
| **Proof, not promises** | 194 tests (122 unit + 16 integration + 56 staging-load) in 65 s; PR pipelines with mocked APIs, nightly pipelines with real ones |

## Quick Start

```bash
cp .env.example .env
docker-compose up -d          # Redis, MinIO, Vault, PostgreSQL 16, Prometheus, Grafana
pip install -e ".[dev]"
alembic upgrade head          # migrations up to 009_create_documents_facts
pytest tests -v               # 194 passed in 65.38s
uvicorn llm_client.agent:app --port 8000   # or: python -m llm_client.agent
```

Full setup (BGE reranker, spaCy model, smoke checks, local dev without Vault): see the [complete documentation](./analytics/README.md#quick-start).

## Architecture in one picture

```
Streamlit UI (:8501) ──HTTP/SSE──► FastAPI agent-service (:8000)
                                     ├─ LangGraph agent (+ cycle detection, LLM Router)
                                     ├─ RAG pipeline: BM25 + vector → RRF → BGE rerank
                                     └─ cancel plane: Redis pub/sub DB 0
Redis (DB0 cancel · DB1 checkpoint WAL · DB2 semantic cache)
PostgreSQL 16 (pgvector + tsvector) · MinIO (files 30d / forensic 90d)
Vault transit (AES-256-GCM) · Prometheus :9090 · Grafana :3000
```

Detailed layer diagram, containers and ports: [analytics/ARCHITECTURE-SCHEMA.md](./analytics/ARCHITECTURE-SCHEMA.md).

## Documentation

| Document | What's inside |
|---|---|
| [analytics/README.md](./analytics/README.md) | **Full documentation** — architecture, phases MVP/ALPHA/BETA, configuration, testing, CI/CD, troubleshooting |
| [analytics/ARCHITECT.md](./analytics/ARCHITECT.md) | Architecture decisions: C4 diagrams, sequences, ADR-001..020, trade-offs |
| [analytics/ARCHITECTURE-SCHEMA.md](./analytics/ARCHITECTURE-SCHEMA.md) | Architecture schema actualized against the code (layers, ports, cancel plane, dual-stream logging) |
| [analytics/PROMPTS-AUDIT-2026-12-06.md](./analytics/PROMPTS-AUDIT-2026-12-06.md) | Prompt-by-prompt audit: all 116 prompts from 5 `*PROMPTS.md` files checked against the source code |
| [analytics/\*PROMPTS.md](./analytics/) | Original prompt engineering documents (MVP, ALPHA, BETA, UI, AG) |

## Project status

Three phases delivered and audited (2026-12-06):

- **MVP** — cancel transport, S3-only storage, PII detection, dual-stream logging, KMS: **26/27 prompts fully implemented**
- **ALPHA** — rerankers, PostgreSQL FTS, hybrid RAG, evaluation framework, CI: **34/36 prompts fully implemented**
- **BETA** — Redis eviction policy, semantic cache, LLM router, tool calling, MCP preview: **37/37 prompts implemented**
- **UI / AG** — Streamlit client and agent service: **11/16 prompts fully implemented**, known gaps tracked in the audit

Known issues found by the audit are tracked in [PROMPTS-AUDIT-2026-12-06.md](./analytics/PROMPTS-AUDIT-2026-12-06.md) (e.g. malformed push trigger in `phase1-ci.yml`).

## Contributing

Trunk-based branching, Conventional Commits, ruff + mypy must pass, all tests green. See [CONTRIBUTING.md](./CONTRIBUTING.md) and [AGENTS.md](./AGENTS.md).

## License

[Apache License 2.0](./LICENSE)
