# OriaAI — Environment Variables Reference

All OriaAI configuration is environment-driven. The application reads variables from a `.env` file in the repository root — create it from the template:

```bash
cp .env.example .env
```

The config layer (Pydantic settings with fail-fast validation) rejects invalid combinations at startup — see [Validation rules](#validation-rules).

> **Docker note.** When services run inside the docker-compose network, `docker-compose.yml` overrides several connection variables for containers (`REDIS_URL`, `REDIS_CHECKPOINT_URL`, `REDIS_SEMANTIC_CACHE_URL`, `DATABASE_URL`, `S3_ENDPOINT`, `RERANKER_MODEL_DIR`, `LOCAL_EMBEDDING_MODEL_DIR`, …). Host-side values from `.env` apply to locally-run processes, such as the Streamlit UI and CLI scripts.

**Contents:** [General](#general--environment) · [Vault / KMS](#vault--kms) · [Redis](#redis) · [Checkpoints](#checkpoints) · [Semantic cache](#semantic-cache) · [Semantic cache pilot criteria](#semantic-cache-pilot-criteria) · [Facts cache](#facts-cache) · [Cost-aware router](#cost-aware-router) · [PostgreSQL](#postgresql) · [MinIO / S3](#minio--s3) · [S3 access-log auditing](#s3-access-log-auditing) · [PII detection](#pii-detection) · [Agent service & cycle detection](#agent-service--cycle-detection) · [LLM providers](#llm-providers) · [Rerankers](#rerankers) · [RAG pipeline](#rag-pipeline) · [Vector store & embeddings](#vector-store--embeddings) · [Web search & tools](#web-search--tools) · [MCP server](#mcp-server) · [Observability & ports](#observability--ports) · [UI latency benchmark](#ui-latency-benchmark) · [Validation rules](#validation-rules)

---

## General & environment

| Variable | Default | Description |
|---|---|---|
| `ENVIRONMENT` | `dev` | Deployment mode: `dev` / `staging` / `prod`. Controls fail-fast validation strictness. |
| `FORENSIC_STREAM_ENABLED` | `false` | Enables the encrypted forensic logging stream. `true` requires a reachable Vault. `false` is **rejected at startup when `ENVIRONMENT=prod`**. Dev default keeps local startup free of a Vault dependency. |
| `OPERATIONAL_LOG_SINK` | `stdout` | Destination for operational (PII-masked) logs: `stdout` / `loki` / `elk`. |
| `OPERATIONAL_LOG_LOKI_URL` | `http://loki:3100` | Loki endpoint used when `OPERATIONAL_LOG_SINK=loki`. |
| `OPERATIONAL_LOG_ES_URL` | `http://elasticsearch:9200` | Elasticsearch endpoint used when `OPERATIONAL_LOG_SINK=elk`. |

## Vault / KMS

| Variable | Default | Description |
|---|---|---|
| `KMS_PROVIDER` | `vault` | Key-management backend: `vault` (runtime) or `local` (**tests only** — no real key security). |
| `VAULT_ADDR` | `http://vault:8200` | HashiCorp Vault address (dev-mode container by default). |
| `VAULT_TOKEN` | `root` | Vault token. Local dev mode uses the root token; use a scoped token/policy in real deployments. |
| `VAULT_TRANSIT_KEY` | `forensic-aes256-gcm` | Vault transit key used to encrypt forensic log records (created by `vault-init`, type `aes256-gcm96`). |

## Redis

| Variable | Default | Description |
|---|---|---|
| `REDIS_URL` | `redis://127.0.0.1:6380/0` | Redis DB 0 — pub/sub cancellation channel. Host port is 6380 to avoid conflicts with a local Redis on 6379. |
| `REDIS_SEMANTIC_CACHE_URL` | `redis://127.0.0.1:6380/2` | Redis DB 2 — semantic answer cache (isolated from DB 0 and DB 1). |

## Checkpoints

| Variable | Default | Description |
|---|---|---|
| `REDIS_CHECKPOINT_URL` | `redis://redis:6379/1` | Redis DB 1 — checkpoint write-ahead log (ADR-010). |
| `REDIS_CHECKPOINT_TTL_SECONDS` | `86400` | TTL of checkpoint records in Redis. |
| `REDIS_CHECKPOINT_MAXMEMORY_POLICY` | `allkeys-lru` | Global Redis eviction policy (ADR-011). Eviction is safe: the composite checkpointer recovers evicted checkpoints from PostgreSQL. |
| `CHECKPOINT_BACKEND` | `redis_postgres` | Checkpoint storage: `redis_postgres` (composite, recommended), `redis_only` (faster, less durable), `postgres_only` (slower, most durable). |
| `CHECKPOINT_FLUSH_INTERVAL_SECONDS` | `5` | Background flusher: seconds between periodic buffer flushes to PostgreSQL. |
| `CHECKPOINT_FLUSH_BATCH_SIZE` | `50` | Buffer size that triggers an immediate flush. |

## Semantic cache

| Variable | Default | Description |
|---|---|---|
| `SEMANTIC_CACHE_ENABLED` | `true` | Enables the Redis semantic answer cache (Tier 3). |
| `SEMANTIC_CACHE_TTL_SECONDS` | `86400` | How long cached answers stay valid. |
| `SEMANTIC_CACHE_SIMILARITY_THRESHOLD` | `0.92` | Minimum embedding similarity for a cache hit. |
| `SEMANTIC_CACHE_MAX_ENTRIES` | `10000` | Maximum number of cached entries. |
| `SEMANTIC_CACHE_INVALIDATION_TIMEOUT_SECONDS` | `60` | Latency budget: a document update must invalidate affected cached answers within this many seconds. |

## Semantic cache pilot criteria

Thresholds used by the A/B test runner (`scripts/ab_test_semantic_cache.py`) to approve or roll back the semantic cache.

| Variable | Default | Description |
|---|---|---|
| `PILOT_SEMANTIC_CACHE_HIT_RATE_THRESHOLD` | `0.15` | Hit rate required for PASS (> 15%). |
| `PILOT_SEMANTIC_CACHE_STALE_RATE_THRESHOLD` | `0.01` | Stale-answer rate that triggers ROLLBACK (> 1%). |
| `PILOT_SEMANTIC_CACHE_HIT_LATENCY_MS` | `100.0` | Cache-hit latency required for PASS (< 100 ms). |
| `PILOT_SEMANTIC_CACHE_ROLLBACK_HIT_RATE` | `0.10` | Hit rate below which ROLLBACK fires (< 10%). |
| `PILOT_SEMANTIC_CACHE_AVG_LLM_COST_USD` | `0.001` | Average LLM call cost ($ per call) used to compute cost savings. |

## Facts cache

PostgreSQL Tier-1 facts extraction at document indexing time. Reduces RAG context by 60–80%.

| Variable | Default | Description |
|---|---|---|
| `FACTS_EXTRACTION_ENABLED` | `true` | Extract compact facts from documents at index time. |
| `FACTS_EXTRACTOR_MODEL` | `gpt-4o-mini` | LLM used for facts extraction. |
| `FACTS_EXTRACTION_MAX_FACTS_PER_DOC` | `10` | Maximum facts stored per document. |
| `FACTS_EMBEDDING_MODEL` | `text-embedding-3-small` | Embedding model for fact vectors. |
| `FACTS_EMBEDDING_DIMENSION` | `1536` | Embedding vector dimension. |

## Cost-aware router

| Variable | Default | Description |
|---|---|---|
| `LLM_ROUTER_ENABLED` | `false` | Enable the cost-aware model router. |
| `LLM_ROUTER_DEFAULT_POLICY` | `cost_priority` | Routing policy: `cost` / `latency` / `quality` / `priority`. |
| `LLM_ROUTER_COST_GUARD_THRESHOLD` | `0.8` | When monthly budget usage exceeds this ratio, traffic auto-switches to the cheapest model. |
| `LLM_ROUTER_TRAFFIC_SPLIT` | `{"openai:gpt-4o-mini": 0.7, "openai:gpt-4o": 0.3}` | Traffic split ratios (JSON) for the `cost_priority` policy. |
| `LLM_ROUTER_TRAFFIC_PERCENT` | `0` | Percentage of traffic routed through the router (migration rollout). |
| `LLM_ROUTER_SHADOW_MODE` | `true` | Log routing decisions without applying them (safe rollout). |
| `LLM_MONTHLY_BUDGET_USD` | `100.0` | Monthly budget for LLM calls. |
| `LLM_CIRCUIT_BREAKER_ERROR_THRESHOLD` | `0.5` | Error rate that opens the circuit breaker for a provider. |
| `MODEL_COSTS_CONFIG_PATH` | `/app/config/model_costs.yaml` | Optional YAML file with custom per-model costs. |
| `MODEL_CAPABILITIES_CONFIG_PATH` | `/app/config/model_capabilities.yaml` | Optional YAML file with custom per-model capabilities. |
| `ADMIN_TOKEN` | *(empty)* | Admin token for `/admin/*` endpoints. **Required in production.** |
| `REACT_PROMPT_VARIANT` | `v1_strict` | ReAct prompt variant for the tool-capability adapter: `v1_strict` / `v2_tolerant` / `v3_cot`. |

## PostgreSQL

| Variable | Default | Description |
|---|---|---|
| `DATABASE_URL` | `postgresql+asyncpg://postgres:postgres@localhost:5434/llm_client` | PostgreSQL 16 connection (host port 5434; `postgres:5432` inside the compose network). |
| `PG_TEXT_SEARCH_CONFIG` | `english` | Full-text search configuration (`english` / `russian` / custom). |
| `PG_FUZZY_MATCHING_ENABLED` | `false` | Enable `pg_trgm` fuzzy matching for search. |

## MinIO / S3

The only file backend is S3-compatible storage (`S3CompatibleStorage`) — MinIO in dev, AWS S3 in prod. MinIO is **mandatory** for local development.

| Variable | Default | Description |
|---|---|---|
| `MINIO_ROOT_USER` | `minioadmin` | MinIO root user (console login at `http://localhost:9001`). |
| `MINIO_ROOT_PASSWORD` | `minioadmin` | MinIO root password. |
| `S3_ENDPOINT` | `http://minio:9000` | S3-compatible endpoint (MinIO locally, AWS S3 in prod). |
| `S3_ACCESS_KEY` | `minioadmin` | S3 access key. |
| `S3_SECRET_KEY` | `minioadmin` | S3 secret key. |
| `S3_BUCKET` | `llm-client-files` | Operational files bucket (30-day lifecycle rule). |
| `S3_FORENSIC_BUCKET` | `llm-client-forensic` | Forensic records bucket (90-day lifecycle rule). |
| `S3_RESTRICTED_ACCESS_KEY` | `files-ro` | Files-only MinIO identity used by the forensic `AccessDenied` regression test (created by `minio-init`). |
| `S3_RESTRICTED_SECRET_KEY` | `files-ro-secret` | Secret for the restricted identity. |

## S3 access-log auditing

| Variable | Default | Description |
|---|---|---|
| `ACCESS_LOG_INGEST_ENABLED` | `false` | Poll S3 access logs and stream them to the forensic stream. Requires `FORENSIC_STREAM_ENABLED=true`. |
| `ACCESS_LOG_POLL_INTERVAL_SECONDS` | `300` | Polling period in seconds (minimum 60 — no per-second polling). |
| `S3_ACCESS_LOG_ALLOWLIST` | `llm-client-service` | Comma-separated requesters allowed to touch the forensic bucket. |
| `SECURITY_ALERT_WEBHOOK_URL` | *(Slack webhook)* | Alert target when a non-allow-listed requester accesses S3. |

## PII detection

| Variable | Default | Description |
|---|---|---|
| `PII_DETECTOR_ENABLED` | `true` | Master switch. `false` = no-op detector (dev/test convenience). The docker-compose dev container sets this to `false`. |
| `PII_DETECTOR_SPACY_MODEL` | `en_core_web_md` | spaCy model used by Presidio. Install with `python -m spacy download en_core_web_md`. |
| `PII_METADATA_ENABLED` | `true` | Persist `pii_score` / `pii_entities` (types + positions only, never raw PII) into message metadata. |
| `PII_LOW_THRESHOLD` | `0.3` | UI badge band: score below this renders green. |
| `PII_HIGH_THRESHOLD` | `0.7` | UI badge band: score at or above this renders red (between LOW and HIGH renders amber). |

## Agent service & cycle detection

| Variable | Default | Description |
|---|---|---|
| `AGENT_SERVICE_URL` | `http://127.0.0.1:8000` | URL the Streamlit UI (and other clients) use to reach the agent service. |
| `AGENT_SERVICE_PORT` | `8000` | Port the agent service listens on inside the container. |
| `AGENT_SERVICE_HOST_PORT` | `8000` | Host port published for the agent service. Change if 8000 is taken — keep `AGENT_SERVICE_URL` in sync. |
| `CYCLE_DETECTION_ENABLED` | `true` | Toggle state-delta cycle detection for agent iterations. |
| `CYCLE_DETECTION_THRESHOLD` | `0.95` | Similarity threshold at which two consecutive iterations are flagged as a cycle. |

## LLM providers

| Variable | Default | Description |
|---|---|---|
| `LLM_PROVIDER` | `openai` | Provider: `openai` / `anthropic` / `ollama` / `custom-openai` / `zai`. |
| `OPENAI_API_KEY` | *(empty)* | **Required at import time when `LLM_PROVIDER=openai`.** |
| `OPENAI_MODEL` | `gpt-4o-mini` | Default OpenAI chat model. |
| `ANTHROPIC_API_KEY` | *(empty)* | Anthropic API key (`LLM_PROVIDER=anthropic`). |
| `ANTHROPIC_MODEL` | `claude-3-haiku` | Anthropic model (also used as a cost-aware router fallback). |
| `ANTHROPIC_MAX_TOKENS` | `4096` | Max tokens for Anthropic calls. |
| `CUSTOM_OPENAI_API_KEY` | *(empty)* | API key for any OpenAI-compatible endpoint (`LLM_PROVIDER=custom-openai`). |
| `CUSTOM_OPENAI_BASE_URL` | `https://api.myprovider.com/v1` | Base URL of the OpenAI-compatible endpoint. |
| `CUSTOM_OPENAI_MODEL` | *(empty)* | Model name on the custom endpoint. |
| `ZAI_API_KEY` | *(empty)* | Zhipu AI (z.ai) key (`LLM_PROVIDER=zai`). |
| `ZAI_BASE_URL` | `https://api.z.ai/api/paas/v4` | Zhipu AI endpoint. |
| `ZAI_MODEL` | `glm-4.5` | Zhipu AI model. |
| `ORYA_PROXY_URL` | *(commented out)* | Optional HTTPS proxy in front of the ZAI endpoint — see [ORYA_PROXY_CONFIG.md](ORYA_PROXY_CONFIG.md). |
| `ORYA_PROXY_KEY` | *(commented out)* | API key for the OryaSecurity proxy. |

## Rerankers

| Variable | Default | Description |
|---|---|---|
| `RERANKER_ENABLED` | `true` | Enable reranking in the RAG pipeline. |
| `RERANKER_DEFAULT` | `bge` | Default implementation: `bge` / `cohere` / `identity`. Falls back to `bge` if `cohere` is selected without an API key. |
| `RERANKER_NAME` | `bge` | Primary reranker name from the registry. |
| `RERANKER_MODEL_NAME` | `BAAI/bge-reranker-base` | HuggingFace model id (278M parameters, ~600 MB). |
| `RERANKER_MODEL_DIR` | `./models/bge-reranker-base` | Local model cache dir (`/app/models/bge-reranker-base` inside the container). Downloaded by `scripts/download_bge_reranker.py`. |
| `RERANKER_DEVICE` | `cpu` | Inference device: `cpu` / `cuda`. |
| `RERANKER_MAX_LENGTH` | `512` | Max sequence length. |
| `RERANKER_BATCH_SIZE` | `8` | Inference batch size (8 for CPU, 32 for GPU). |
| `RERANKER_FALLBACK_CHAIN` | *(empty)* | Comma-separated fallback chain (e.g. `cohere,bge,identity`). |
| `RERANKER_TOP_K` | `5` | Top-K documents kept after reranking (set in `docker-compose.yml`). |
| `COHERE_API_KEY` | *(empty)* | Cohere rerank API key (optional alternative reranker). |
| `COHERE_RERANK_MODEL` | `rerank-multilingual-v3.0` | Cohere rerank model (`rerank-multilingual-v3.0` / `rerank-english-v3.0`). |
| `COHERE_TIMEOUT_SECONDS` | `10` | Timeout for Cohere rerank calls. |
| `COHERE_MONTHLY_BUDGET` | `50` | Monthly budget for Cohere reranking (USD). |

## RAG pipeline

| Variable | Default | Description |
|---|---|---|
| `RAG_RETRIEVAL_STRATEGY` | `hybrid` | Retrieval strategy: `vector` / `bm25` / `hybrid`. |
| `RAG_BM25_WEIGHT` | `0.5` | BM25 weight in hybrid fusion (0..1). |
| `RAG_VECTOR_WEIGHT` | `0.5` | Vector weight in hybrid fusion (0..1). |
| `RAG_HYBRID_TOP_K` | `50` | Top-K documents after hybrid fusion. |

## Vector store & embeddings

| Variable | Default | Description |
|---|---|---|
| `VECTOR_STORE_KIND` | `none` | Vector store: `none` (indexing off) / `chroma` (`pip install -e ".[vector]"`) / `pgvector`. |
| `EMBEDDING_PROVIDER` | `openai` | `openai` / `custom-openai` / `zai` / `local` / `none`. Cloud providers without an API key silently fall back to `local`. |
| `EMBEDDING_MODEL` | `text-embedding-3-small` | Cloud embedding model. |
| `LOCAL_EMBEDDING_MODEL` | `BAAI/bge-m3` | Local embedding model (used for `local` provider or fallback). |
| `LOCAL_EMBEDDING_MODEL_DIR` | `./models/bge-m3` | Local model cache dir (`/app/models/bge-m3` inside the container). Downloaded by `scripts/download_embedding_model.py` (~2.2 GB). |
| `LOCAL_EMBEDDING_DEVICE` | `cpu` | Device for local embeddings. |
| `CHROMA_PERSIST_DIR` | `./chroma_db` | Chroma persistence dir when `VECTOR_STORE_KIND=chroma`. |

## Web search & tools

| Variable | Default | Description |
|---|---|---|
| `TOOLS_ENABLED` | `file_export,web_search,rag_query` | Tools enabled at startup (comma-separated or JSON array). |
| `TAVILY_API_KEY` | *(empty)* | **Required when `web_search` is enabled** (enforced by `scripts/start.ps1`). |
| `TAVILY_API_URL` | `https://api.tavily.com/search` | Tavily search endpoint. |
| `TAVILY_SEARCH_DEPTH` | `basic` | Search depth: `basic` / `advanced`. |
| `TAVILY_TIMEOUT_SECONDS` | `10.0` | Timeout for Tavily calls. |
| `TAVILY_SNIPPET_MAX_CHARS` | `500` | Maximum characters per result snippet. |

## MCP server

| Variable | Default | Description |
|---|---|---|
| `MCP_SERVER_ENABLED` | `false` | Enable the MCP server preview (exposes `rag_query`, `file_export`, `web_search` as MCP tools). |
| `MCP_SERVER_TRANSPORT` | `sse` | Transport: `sse` (preview) / `websocket` (planned for production). |

## Observability & ports

| Variable | Default | Description |
|---|---|---|
| `PROMETHEUS_PORT` | `9090` | Host port for Prometheus. Change if 9090 is taken. |
| `GRAFANA_PORT` | `3000` | Host port for Grafana. Change if 3000 is taken. |
| `GRAFANA_ADMIN_USER` | `admin` | Grafana admin login. |
| `GRAFANA_ADMIN_PASSWORD` | `admin` | Grafana admin password. |
| `SLACK_WEBHOOK_URL` | *(placeholder)* | Slack webhook for Grafana alerts (architecture ideality notifications). |
| `IDEALIDAD_PHASE` | `Phase 1` | Currently active roadmap phase (used for phase-boundary annotations in Grafana). |

## UI latency benchmark

Settings for `scripts/ui_latency_benchmark.py` and the mock agent service.

| Variable | Default | Description |
|---|---|---|
| `UI3_ENABLED` | `false` | Enable/disable Streamlit fragments. |
| `UI3_FPS_THRESHOLD` | `1.3` | Minimum `token_fps_with_fragments / token_fps` ratio for fragments to be approved. |
| `MOCK_PORT` | `8765` | Mock agent-service port for the benchmark. |
| `STREAMLIT_PORT` | `8502` | Streamlit port for the benchmark. |
| `MOCK_TOKEN_COUNT` | `1000` | Number of tokens the mock service emits. |
| `MOCK_TOKEN_DELAY_MS` | `50` | Delay between tokens (ms). |
| `BENCHMARK_TOKENS_TO_COLLECT` | `500` | Tokens collected before measuring FPS. |

---

## Validation rules

The config layer fails fast at startup on inconsistent combinations:

| Rule | Behavior |
|---|---|
| `ENVIRONMENT=prod` + `FORENSIC_STREAM_ENABLED=false` | Startup **rejected** — forensic logging is mandatory in production. |
| `ACCESS_LOG_INGEST_ENABLED=true` without `FORENSIC_STREAM_ENABLED=true` | Startup **rejected** — access-log ingestion writes to the forensic stream. |
| `LLM_PROVIDER=openai` without `OPENAI_API_KEY` | **Required at import time.** |
| `KMS_PROVIDER=local` in production | Intended for **tests only** — use `vault`. |
| `web_search` in `TOOLS_ENABLED` without `TAVILY_API_KEY` | `scripts/start.ps1` exits with a clear error; disable the tool or provide the key. |

## Related documentation

- [Full README](docs/README.md) — capabilities, architecture, starting & stopping the project
- [`.env.example`](.env.example) — annotated template (source of truth for defaults)
- [ORYA_PROXY_CONFIG.md](ORYA_PROXY_CONFIG.md) — optional proxy configuration for the ZAI provider
