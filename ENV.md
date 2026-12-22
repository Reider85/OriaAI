# OriaAI — Environment Variables Reference

All OriaAI configuration is environment-driven. Local processes and scripts read variables from a `.env` file in the repository root (create it from the template):

```bash
cp .env.example .env
```

The Pydantic settings layer validates fail-fast on inconsistent values when the application starts — see [Validation rules](#validation-rules). For end-to-end RAG, evaluation and scenario guidance, see [`analytics/README.md`](analytics/README.md).

> **Defaults and overrides.** The `Default` column shows the value used by the Python code when a variable is unset. Values in `.env.example` are the recommended local-stack defaults and sometimes differ (for example host Redis port `6380`, container hostnames like `minio`/`vault`, and `RERANKER_DEFAULT=bge`). `docker-compose.yml` also sets several values inside containers; see [Docker Compose overrides](#docker-compose-overrides). For production secret handling, supply secrets through your secret manager or runtime environment rather than committing `.env`.

**Contents:** [General & runtime](#general--runtime) · [Vault / KMS](#vault--kms) · [Redis & checkpoints](#redis--checkpoints) · [Semantic cache](#semantic-cache) · [Semantic cache pilot criteria](#semantic-cache-pilot-criteria) · [Facts cache](#facts-cache) · [LLM providers](#llm-providers) · [Cost-aware router & admin](#cost-aware-router--admin) · [Tools, agent service & MCP](#tools-agent-service--mcp) · [Web search](#web-search) · [RAG retrieval](#rag-retrieval) · [Rerankers](#rerankers) · [Vector store & embeddings](#vector-store--embeddings) · [PostgreSQL](#postgresql) · [MinIO / S3](#minio--s3) · [S3 access-log auditing](#s3-access-log-auditing) · [PII detection](#pii-detection) · [Observability, ports & ideality](#observability-ports--ideality) · [UI & browser runtime](#ui--browser-runtime) · [UI latency benchmark](#ui-latency-benchmark) · [Docker Compose overrides](#docker-compose-overrides) · [Validation rules](#validation-rules) · [Current wiring notes](#current-wiring-notes) · [Test-only & internal variables](#test-only--internal-variables) · [Related documentation](#related-documentation)

---

## General & runtime

| Variable | Default | Allowed / notes | Description |
|---|---|---|---|
| `ENVIRONMENT` | `dev` | `dev`, `staging`, `prod` | Deployment mode. `prod` requires `FORENSIC_STREAM_ENABLED=true` and `ADMIN_TOKEN`. |
| `FORENSIC_STREAM_ENABLED` | `false` | boolean | Enables the encrypted forensic log stream. Requires reachable Vault when `KMS_PROVIDER=vault`; must be `true` in prod. |
| `OPERATIONAL_LOG_SINK` | `stdout` | `stdout`, `loki`, `elk` | Destination for PII-masked operational logs. |
| `OPERATIONAL_LOG_LOKI_URL` | `http://loki:3100` | URL | Loki endpoint used with `OPERATIONAL_LOG_SINK=loki`. |
| `OPERATIONAL_LOG_ES_URL` | `http://elasticsearch:9200` | URL | Elasticsearch endpoint used with `OPERATIONAL_LOG_SINK=elk`. |
| `LLM_INVOKE_TIMEOUT_SECONDS` | `120.0` | float > 0 | Timeout budget passed to graph/MCP builders for model/tool invocations. Validated > 0. See [current wiring notes](#current-wiring-notes) for effective timeout behavior. |

## Vault / KMS

| Variable | Default | Allowed / notes | Description |
|---|---|---|---|
| `KMS_PROVIDER` | `vault` | `vault`, `local` | Encryption key backend. `local` is intended for tests/local dev only; use a real KMS/Vault in production. |
| `VAULT_ADDR` | `http://127.0.0.1:8200` | URL | HashiCorp Vault address (dev container template uses `http://vault:8200`). |
| `VAULT_TOKEN` | `root` | string | Vault token. Dev mode uses `root`; production should use a scoped token/policy. |
| `VAULT_TRANSIT_KEY` | `forensic-aes256-gcm` | string | Transit key created by `vault-init` (type `aes256-gcm96`) for forensic AES-256-GCM encryption. |

## Redis & checkpoints

Redis logical databases are intentionally isolated: **DB 0** pub/sub cancellation, **DB 1** checkpoint write-ahead log, **DB 2** semantic cache. Host port `6380` maps to container port `6379` in Compose.

| Variable | Default | Allowed / notes | Description |
|---|---|---|---|
| `REDIS_URL` | `redis://127.0.0.1:6379/0` | Redis URL, DB 0 | Pub/sub cancellation channel. `.env.example` uses host port `6380` (`redis://127.0.0.1:6380/0`); inside Compose it is overridden to `redis://redis:6379/0`. Do not point this at DB 1/2. |
| `REDIS_CHECKPOINT_URL` | `redis://127.0.0.1:6379/1` | Redis URL, DB 1 | Checkpoint WAL. `.env.example` uses `redis://redis:6379/1`; Compose injects the in-network URL. |
| `REDIS_CHECKPOINT_TTL_SECONDS` | `86400` | integer seconds | TTL of checkpoint records in Redis. |
| `REDIS_CHECKPOINT_MAXMEMORY_POLICY` | `allkeys-lru` | Redis eviction policy | Global Redis eviction policy. Eviction is safe for checkpoints because the composite backend recovers them from PostgreSQL. |
| `CHECKPOINT_BACKEND` | `redis_postgres` | `redis_postgres`, `redis_only`, `postgres_only` | Checkpoint storage. `redis_postgres` is the durable default composite; `redis_only` is faster/less durable; `postgres_only` is slower/most durable. |
| `CHECKPOINT_FLUSH_INTERVAL_SECONDS` | `5` | positive number | Interval between background buffer flushes to PostgreSQL. |
| `CHECKPOINT_FLUSH_BATCH_SIZE` | `50` | positive integer | Buffered write count that triggers an immediate PostgreSQL flush. |

## Semantic cache

Semantic answer cache in Redis DB 2 (Tier 3). See [`analytics/README.md`](analytics/README.md#caches-and-cost-control) for current behavior and limitations.

| Variable | Default | Allowed / notes | Description |
|---|---|---|---|
| `REDIS_SEMANTIC_CACHE_URL` | `redis://127.0.0.1:6379/2` | Redis URL; DB must not be 0 or 1 when cache is enabled | Cache Redis connection. `.env.example` uses host port `6380`; Compose overrides to `redis://redis:6379/2`. |
| `SEMANTIC_CACHE_ENABLED` | `true` | boolean | Master switch for the semantic answer cache. Disable for local/offline runs without OpenAI embeddings or when freshness matters most. |
| `SEMANTIC_CACHE_TTL_SECONDS` | `86400` | positive integer | Validity window for cached answers. |
| `SEMANTIC_CACHE_SIMILARITY_THRESHOLD` | `0.92` | float, typically 0-1 | Minimum cosine similarity for a cache hit. |
| `SEMANTIC_CACHE_MAX_ENTRIES` | `10000` | positive integer | Soft entry cap; current implementation relies on Redis LRU rather than hard trimming. |
| `SEMANTIC_CACHE_INVALIDATION_TIMEOUT_SECONDS` | `60` | integer seconds | Target latency budget for invalidating answers affected by document updates/deletes. Update/delete paths perform invalidation synchronously; this value is not used as a separate timer. |

## Semantic cache pilot criteria

Thresholds read by `scripts/ab_test_semantic_cache.py` to classify pilot PASS/PARTIAL/ROLLBACK.

| Variable | Default | Description |
|---|---|---|
| `PILOT_SEMANTIC_CACHE_HIT_RATE_THRESHOLD` | `0.15` | Required hit rate for PASS (> 15%). |
| `PILOT_SEMANTIC_CACHE_STALE_RATE_THRESHOLD` | `0.01` | Stale-answer rate above which ROLLBACK is required (> 1%). |
| `PILOT_SEMANTIC_CACHE_HIT_LATENCY_MS` | `100.0` | Required average cache-hit latency for PASS (< 100 ms). |
| `PILOT_SEMANTIC_CACHE_ROLLBACK_HIT_RATE` | `0.10` | Hit rate below which ROLLBACK fires (< 10%). |
| `PILOT_SEMANTIC_CACHE_AVG_LLM_COST_USD` | `0.001` | Average LLM call cost used to estimate savings ($/call). |

## Facts cache

Index-time fact extraction into PostgreSQL `documents_facts` (migration 009). Uses OpenAI clients directly in the current implementation.

| Variable | Default | Allowed / notes | Description |
|---|---|---|---|
| `FACTS_EXTRACTION_ENABLED` | `true` | boolean | Extract compact facts from documents at index/update time. Set `false` to avoid index-time LLM/embedding calls. |
| `FACTS_EXTRACTOR_MODEL` | `gpt-4o-mini` | `gpt-4o-mini`, `gpt-4o`, `gpt-3.5-turbo` | OpenAI chat model used by `FactsExtractor`. |
| `FACTS_EXTRACTION_MAX_FACTS_PER_DOC` | `10` | integer > 0 | Maximum facts stored per document. |
| `FACTS_EMBEDDING_MODEL` | `text-embedding-3-small` | `text-embedding-3-small`, `text-embedding-3-large` | Embedding model for facts (also used by semantic cache in current code). |
| `FACTS_EMBEDDING_DIMENSION` | `1536` | `1536`, `3072` | Fact embedding dimension (must match the embedding model and DB column). |

## LLM providers

`LLM_PROVIDER` is normalized to uppercase internally. Provider-specific keys are read at request/tool time; startup validation requires the key for the selected provider.

| Variable | Default | Allowed / notes | Description |
|---|---|---|---|
| `LLM_PROVIDER` | `openai` | `openai`, `anthropic`, `ollama`, `custom-openai`, `zai` (case-insensitive) | Chat provider. `ollama` is accepted by validation but the full provider is not implemented in this revision (raises `NotImplementedError`, falls back to a placeholder response on the simple path). |
| `OPENAI_API_KEY` | empty | required when `LLM_PROVIDER=openai` | OpenAI API key. Also used by OpenAI embeddings/facts/semantic cache where applicable. |
| `OPENAI_MODEL` | `gpt-4o-mini` | model id | Default OpenAI chat model. |
| `ANTHROPIC_API_KEY` | empty | string | Anthropic key. Required for the Anthropic provider/fallback when Anthropic is actually selected. |
| `ANTHROPIC_MODEL` | `claude-3-haiku` | model id | Anthropic model (also the router's Anthropic fallback model). |
| `ANTHROPIC_MAX_TOKENS` | `4096` | integer | Max output tokens for Anthropic calls. |
| `CUSTOM_OPENAI_API_KEY` | empty | required for `LLM_PROVIDER=custom-openai` | API key for any OpenAI-compatible endpoint. |
| `CUSTOM_OPENAI_BASE_URL` | `https://api.myprovider.com/v1` in template; code default empty | required for `custom-openai` | Base URL of the custom endpoint. |
| `CUSTOM_OPENAI_MODEL` | empty | required for `custom-openai` | Model name on the custom endpoint (also used as embedding model if `EMBEDDING_PROVIDER=custom-openai`). |
| `ZAI_API_KEY` | empty | required for `LLM_PROVIDER=zai` | Zhipu AI (z.ai) API key. |
| `ZAI_BASE_URL` | `https://api.z.ai/api/paas/v4` | URL | Zhipu AI endpoint. |
| `ZAI_MODEL` | `glm-4.5` | model id | Zhipu AI chat model. |
| `ORYA_PROXY_URL` | empty | http/https URL; requires `ORYA_PROXY_KEY` when set for ZAI | Optional HTTPS proxy in front of the ZAI endpoint. Must start with `http://` or `https://`. See [`ORYA_PROXY_CONFIG.md`](ORYA_PROXY_CONFIG.md). |
| `ORYA_PROXY_KEY` | empty | required when `ORYA_PROXY_URL` is set with ZAI | API key for the OryaSecurity proxy. |

## Cost-aware router & admin

| Variable | Default | Allowed / notes | Description |
|---|---|---|---|
| `LLM_ROUTER_ENABLED` | `false` | boolean | Master switch for the cost-aware `LLMRouter`. |
| `LLM_ROUTER_DEFAULT_POLICY` | `cost_priority` | `cost_priority`, `latency_priority`, `quality_priority`, `privacy_priority` | Default routing policy. UI request settings may supply `router_policy` per request. |
| `LLM_ROUTER_COST_GUARD_THRESHOLD` | `0.8` | 0 < x <= 1 | Budget usage ratio at which routing switches to the cheapest model. |
| `LLM_ROUTER_TRAFFIC_SPLIT` | `{"openai:gpt-4o-mini": 0.7, "openai:gpt-4o": 0.3}` | JSON object | Traffic split ratios for `cost_priority` routing. |
| `LLM_ROUTER_TRAFFIC_PERCENT` | `0` | integer 0-100 | Percentage of requests routed through the router during rollout. 100 routes all traffic. |
| `LLM_ROUTER_SHADOW_MODE` | `true` | boolean | Log routing decisions/comparisons without applying them (safe rollout). |
| `LLM_MONTHLY_BUDGET_USD` | `100.0` | > 0 | Monthly LLM budget used by the router/cost guard. |
| `LLM_CIRCUIT_BREAKER_ERROR_THRESHOLD` | `0.5` | 0 < x <= 1 | Provider error rate that opens the circuit breaker. |
| `ADMIN_TOKEN` | empty | required in prod; secret | Token for `/admin/*` endpoints, supplied in the `admin_token` header. Startup rejects `ENVIRONMENT=prod` without it. |
| `MODEL_COSTS_CONFIG_PATH` | unset (template `/app/config/model_costs.yaml`) | optional path | YAML file with custom per-model costs. Loaded only if the file exists; otherwise built-in defaults are used. |
| `MODEL_CAPABILITIES_CONFIG_PATH` | unset (template `/app/config/model_capabilities.yaml`) | optional path | YAML file with model capability matrix entries (native tools, ReAct support, context, latency, cost). Loaded only if the file exists. |
| `REACT_PROMPT_VARIANT` | `v1_strict` | `v1_strict`, `v2_tolerant`, `v3_cot` | Prompt variant for the ReAct tool-calling fallback. Unknown values log a warning and fall back to `v1_strict`. |

## Tools, agent service & MCP

| Variable | Default | Allowed / notes | Description |
|---|---|---|---|
| `TOOLS_ENABLED` | `file_export,web_search,rag_query` | comma-separated names or JSON array | Tools registered at startup. Names: `file_export`, `web_search`, `rag_query`; unknown names are ignored in request overrides, invalid top-level values are rejected. A request's `settings.tools_enabled` can select another subset for that request. |
| `AGENT_SERVICE_HOST` | `0.0.0.0` | bind host | Host interface used by `python -m llm_client.agent`. |
| `AGENT_SERVICE_PORT` | `8000` | integer | Port the agent service listens on inside the process/container. |
| `AGENT_SERVICE_HOST_PORT` | `8000` (Compose interpolation) | integer | Host port published for the agent service. Change together with `AGENT_SERVICE_URL`. |
| `AGENT_SERVICE_URL` | `http://localhost:8000` (template `http://127.0.0.1:8000`) | URL | Agent-service URL used by the Streamlit UI and UI client. |
| `CYCLE_DETECTION_ENABLED` | `true` | boolean | Enable state-delta cycle detection between agent iterations. |
| `CYCLE_DETECTION_THRESHOLD` | `0.95` | float 0-1 | Similarity threshold at which two consecutive iterations are flagged as a cycle. |
| `MCP_SERVER_ENABLED` | `false` | boolean | Enable the MCP server preview (`/mcp/tools`, `/mcp/tools/{name}`, `/mcp/health`). UI toggle is display-only; this env var activates it. |
| `MCP_SERVER_TRANSPORT` | `sse` | `sse`, `websocket` | Transport mode for the MCP preview. |

## Web search

| Variable | Default | Allowed / notes | Description |
|---|---|---|---|
| `TAVILY_API_KEY` | empty | required when `web_search` is in `TOOLS_ENABLED` | Tavily API key; startup validation fails if `web_search` is enabled without it. |
| `TAVILY_API_URL` | `https://api.tavily.com/search` | non-empty URL | Tavily search endpoint. |
| `TAVILY_SEARCH_DEPTH` | `basic` | `basic`, `advanced` | Search depth/cost trade-off. |
| `TAVILY_TIMEOUT_SECONDS` | `10.0` | float > 0 | HTTP timeout for Tavily calls. |
| `TAVILY_SNIPPET_MAX_CHARS` | `500` | integer > 0 | Maximum characters kept per web-search snippet. |

## RAG retrieval

Read by `RetrieverConfig.from_env()` in [`src/llm_client/rag/config.py`](src/llm_client/rag/config.py), `RagPipeline`, and retrieval components. `RetrieverConfig` validates weights strictly between 0 and 1 with a sum of exactly `1.0`, positive top-k values, and at most three fallback-chain entries.

| Variable | Default | Allowed / notes | Description |
|---|---|---|---|
| `RAG_RETRIEVAL_STRATEGY` | `hybrid` | `vector`, `bm25`, `hybrid` | Retrieval mode. `hybrid` fuses vector + BM25; without a vector store it degrades to BM25-only. |
| `RAG_BM25_WEIGHT` | `0.5` | 0 < x < 1; must sum with vector weight to 1.0 | BM25 weight in weighted RRF fusion. |
| `RAG_VECTOR_WEIGHT` | `0.5` | 0 < x < 1; must sum with BM25 weight to 1.0 | Vector weight in weighted RRF fusion. |
| `RAG_HYBRID_TOP_K` | `50` | integer > 0 | Documents retained after RRF fusion before reranking. |
| `VECTOR_TOP_K` | `20` | integer > 0 | Vector candidates to retrieve. Current `HybridRetriever` also uses this as the default per-leg count when no explicit top-k is passed. |
| `VECTOR_FETCH_K` | `40` | integer; relevant for MMR | Number of candidates fetched for MMR diversity selection. |
| `VECTOR_SEARCH_TYPE` | `mmr` | `mmr` or any other value treated as `similarity` | Vector search mode passed to the retriever. |
| `VECTOR_LAMBDA_MULT` | `0.5` | float 0-1 (MMR) | MMR relevance-vs-diversity parameter. |
| `VECTOR_SCORE_THRESHOLD` | `0.0` | float | Declared minimum score threshold. Not applied by the current vector retriever factory; see [current wiring notes](#current-wiring-notes). |
| `BM25_TOP_K` | `20` | integer > 0 | Per-leg BM25 candidate count. Current `HybridRetriever` defaults both legs to `VECTOR_TOP_K` when the pipeline omits an explicit per-strategy value; see [current wiring notes](#current-wiring-notes). |
| `RERANKER_TOP_K` | `5` | integer > 0 | Number of chunks returned after reranking (and the truncation target when reranking is disabled). |
| `RERANKER_ENABLED` | `true` | boolean | Toggle reranking. When false, fused documents are truncated to top-k without reranking. |

## Rerankers

| Variable | Default | Allowed / notes | Description |
|---|---|---|---|
| `RERANKER_NAME` | `bge` | registered name: `bge`, `cohere`, `identity` | Reranker used by `RagPipeline`. If `cohere` is selected without `COHERE_API_KEY`, config falls back to `bge`. |
| `RERANKER_DEFAULT` | `identity` in registry code; template sets `bge` | registered name | Default reranker for registry consumers (`get_default_reranker`). The pipeline itself reads `RERANKER_NAME`. |
| `RERANKER_FALLBACK_CHAIN` | empty | comma-separated names, max 3, e.g. `cohere,bge,identity` | Ordered fallback chain. When set, names are tried in order on health/failure; when empty, only `RERANKER_NAME` is used. If all fail, identity fallback returns the first top-k fused docs with score 1.0. |
| `RERANKER_MODEL_NAME` | `BAAI/bge-reranker-base` | HuggingFace model id | BGE cross-encoder model (~278M params, ~600 MB download). |
| `RERANKER_MODEL_DIR` | `./models/bge-reranker-base` | path | Local cache dir; if it exists BGE loads from it, otherwise from the model name. Compose overrides to `/app/models/bge-reranker-base`. |
| `RERANKER_DEVICE` | `cpu` | `cpu`, `cuda` | Inference device for BGE. |
| `RERANKER_MAX_LENGTH` | `512` | integer > 0 | Max sequence length passed to the cross-encoder and document truncation length. |
| `RERANKER_BATCH_SIZE` | `8` | integer > 0 | Cross-encoder inference batch size (increase for GPU). |
| `COHERE_API_KEY` | empty | required for Cohere reranker | Cohere API key; the registry/pipeline falls back to BGE if absent. |
| `COHERE_RERANK_MODEL` | `rerank-multilingual-v3.0` | `rerank-multilingual-v3.0`, `rerank-english-v3.0` | Cohere rerank model. |
| `COHERE_TIMEOUT_SECONDS` | `10` | integer seconds | Cohere adapter timeout setting (note: parsed as an integer in the adapter). |
| `COHERE_MONTHLY_BUDGET` | `50` | numeric (USD) | Budget placeholder; not enforced by the current Cohere adapter. |

## Vector store & embeddings

| Variable | Default | Allowed / notes | Description |
|---|---|---|---|
| `VECTOR_STORE_KIND` | `none` | `none`, `chroma`, `pgvector` | Vector backend. `none` disables vector indexing/retrieval (hybrid degrades to BM25). Chroma requires its packages (`llm-client[vector]`; included in the agent Docker image); pgvector requires an available LangChain PGVector adapter (`langchain-postgres` or `langchain-community`). |
| `EMBEDDING_PROVIDER` | `openai` | `openai`, `custom-openai`, `zai`, `local`, `none` | Embedding provider. `none` disables embeddings; cloud providers without usable credentials fall back to local embeddings. |
| `EMBEDDING_MODEL` | `text-embedding-3-small` | model id | Cloud embedding model (used for OpenAI and ZAI; custom-openai uses `CUSTOM_OPENAI_MODEL`). |
| `LOCAL_EMBEDDING_MODEL` | `BAAI/bge-m3` | HuggingFace model id | Local SentenceTransformer model used with `EMBEDDING_PROVIDER=local` or as fallback. |
| `LOCAL_EMBEDDING_MODEL_DIR` | `./models/bge-m3` | path | Local cache dir for `bge-m3` (~2.2 GB). Compose overrides to `/app/models/bge-m3`. |
| `LOCAL_EMBEDDING_DEVICE` | `cpu` | `cpu`, `cuda` | Local embedding inference device. |
| `LOCAL_EMBEDDING_BATCH_SIZE` | `32` | integer > 0 | Local embedding batch size read directly by `LocalSentenceTransformerEmbeddings`. |
| `CHROMA_PERSIST_DIR` | `./chroma_db` | path | Chroma persistence directory when `VECTOR_STORE_KIND=chroma`. Compose overrides to `/app/chroma_db`. |

## PostgreSQL

| Variable | Default | Allowed / notes | Description |
|---|---|---|---|
| `DATABASE_URL` | `postgresql+asyncpg://postgres:postgres@localhost:5434/llm_client` | async SQLAlchemy URL | PostgreSQL 16 connection (host port `5434`; Compose uses `postgres:5432`). Also used for BM25, facts, checkpoints and pgvector. |
| `PG_TEXT_SEARCH_CONFIG` | `english` | PostgreSQL text search config, e.g. `english`, `russian` | Query/config setting for full-text search. Migrations 007/008 generate `search_vector` with hardcoded `english`; see [current wiring notes](#current-wiring-notes). |
| `PG_FUZZY_MATCHING_ENABLED` | `false` | boolean | Enables `pg_trgm` fuzzy matching in the BM25 query variants. Declared in settings; current retriever construction does not pass it through, so see [current wiring notes](#current-wiring-notes). |

## MinIO / S3

`S3CompatibleStorage` is the only file backend (MinIO in dev, AWS S3 or compatible storage in production). MinIO is mandatory for local dev.

| Variable | Default | Allowed / notes | Description |
|---|---|---|---|
| `MINIO_ROOT_USER` | `minioadmin` (template) | string, secret | MinIO root user/console login and source for container S3 credentials. |
| `MINIO_ROOT_PASSWORD` | `minioadmin` (template) | string, secret | MinIO root password. Use a strong unique value outside local dev. |
| `S3_ENDPOINT` | `http://127.0.0.1:9000` | URL | S3-compatible endpoint. Template uses `http://minio:9000`; Compose overrides to `http://minio:9000`. |
| `S3_ACCESS_KEY` | `minioadmin` | string, secret | S3 access key. Compose injects `${MINIO_ROOT_USER}` into the agent container. |
| `S3_SECRET_KEY` | `minioadmin` | string, secret | S3 secret key. Compose injects `${MINIO_ROOT_PASSWORD}` into the agent container. |
| `S3_BUCKET` | `llm-client-files` | bucket name | Operational files/artifacts bucket (30-day lifecycle rule in dev init). |
| `S3_FORENSIC_BUCKET` | `llm-client-forensic` | bucket name | Encrypted forensic records bucket (90-day lifecycle rule in dev init). |
| `S3_RESTRICTED_ACCESS_KEY` | `files-ro` (template/compose default) | string, secret | Files-only MinIO identity used by the forensic `AccessDenied` regression setup; created by `minio-init`. |
| `S3_RESTRICTED_SECRET_KEY` | `files-ro-secret` (template/compose default) | string, secret | Secret for the restricted files-only identity. |

## S3 access-log auditing

| Variable | Default | Allowed / notes | Description |
|---|---|---|---|
| `ACCESS_LOG_INGEST_ENABLED` | `false` | boolean; requires `FORENSIC_STREAM_ENABLED=true` | Poll S3 access logs and stream events to the forensic sink. Startup rejects it when forensic stream is disabled. |
| `ACCESS_LOG_POLL_INTERVAL_SECONDS` | `300` | integer >= 60 | Polling interval (minimum 60 s enforces no per-second polling). |
| `S3_ACCESS_LOG_ALLOWLIST` | `llm-client-service` | comma-separated requesters | Requesters allowed to access the forensic bucket; others trigger an alert. |
| `SECURITY_ALERT_WEBHOOK_URL` | empty (template placeholder Slack webhook) | URL | Webhook notified when a non-allow-listed requester accesses S3. |

## PII detection

| Variable | Default | Allowed / notes | Description |
|---|---|---|---|
| `PII_DETECTOR_ENABLED` | `true` | boolean | Master PII detector switch. `false` makes detection a no-op; Compose dev overrides to `false`. |
| `PII_DETECTOR_SPACY_MODEL` | `en_core_web_md` | installed spaCy model id | Presidio spaCy model. Install with `python -m spacy download en_core_web_md`. |
| `PII_METADATA_ENABLED` | `true` | boolean | Persist `pii_score` and `pii_entities` (types/spans only, never raw PII text) into message metadata. |
| `PII_LOW_THRESHOLD` | `0.3` | float | UI badge band: score below this renders green. |
| `PII_HIGH_THRESHOLD` | `0.7` | float | UI badge band: score at or above this renders red (between LOW and HIGH renders amber). |

## Observability, ports & ideality

| Variable | Default | Allowed / notes | Description |
|---|---|---|---|
| `PROMETHEUS_PORT` | `9090` | host port | Host port for Prometheus (Compose interpolation). |
| `GRAFANA_PORT` | `3000` | host port | Host port for Grafana. |
| `GRAFANA_ADMIN_USER` | `admin` | string | Grafana admin username. |
| `GRAFANA_ADMIN_PASSWORD` | `admin` | string, secret | Grafana admin password. Change outside local dev. |
| `SLACK_WEBHOOK_URL` | empty (template placeholder) | URL | Slack webhook for Grafana alerts/architecture ideality notifications. |
| `IDEALIDAD_PHASE` | `Phase 1` | roadmap phase label | Active phase label used by the ideality metrics exporter and dashboards. |
| `IDEALIDAD_REPO_ROOT` | repository root | path | Root read by `scripts/collect_idealidad_metrics.py` when collecting architecture metrics. |
| `IDEALIDAD_EXPORTER_PORT` | `9101` | integer port | Port the ideality exporter listens on (also configurable via `--port`). |

## UI & browser runtime

| Variable | Default | Allowed / notes | Description |
|---|---|---|---|
| `UI_BACKEND` | `streamlit` | `streamlit` (only implemented backend) | Selects the `UIClient` implementation. Other values raise `NotImplementedError`. |
| `APP_PORT` | `8501` | integer port | Streamlit port used when the UI entry point launches itself (`python -m llm_client.ui.app` / start scripts). The benchmark also sets this for its own Streamlit subprocess. |
| `AGENT_SERVICE_URL` | `http://localhost:8000` | URL | Browser/UI target for the agent service (also listed under [Tools, agent service & MCP](#tools-agent-service--mcp)). |

## UI latency benchmark

Settings used by `scripts/ui_latency_benchmark.py` and `scripts/mock_agent_service.py`.

| Variable | Default | Allowed / notes | Description |
|---|---|---|---|
| `UI3_ENABLED` | `false` | boolean; benchmark flag | Read by `scripts/ui_latency_benchmark.py` to label/select the fragments-on vs fragments-off benchmark mode. The current Streamlit UI always renders with fragments and does not use this variable as a runtime switch. |
| `UI3_FPS_THRESHOLD` | `1.3` | float | Minimum `token_fps_with_fragments / token_fps` ratio required to approve fragments. |
| `MOCK_PORT` | `8765` (benchmark); `8000` (mock service direct default) | integer port | Port for the mock agent service used by the benchmark. |
| `STREAMLIT_PORT` | `8502` | integer port | Streamlit port for the benchmark (separate from normal `8501`). |
| `MOCK_TOKEN_COUNT` | `1000` | integer | Number of tokens the mock service emits. |
| `MOCK_TOKEN_DELAY_MS` | `50` | float milliseconds | Delay between emitted mock tokens. |
| `BENCHMARK_TOKENS_TO_COLLECT` | `500` | integer | Threshold retained from the benchmark specification; not currently read by the benchmark script. |
| `BENCHMARK_STREAM_DURATION` | `10` | float seconds | Stream duration measured by the benchmark. |
| `BENCHMARK_SAMPLE_INTERVAL_MS` | `100` | integer milliseconds | Sampling interval for FPS measurements. |

## Docker Compose overrides

`docker-compose.yml` applies the following container-level values for `agent-service` (and related services). These take precedence over `.env` for processes inside those containers; host UI/scripts continue to use `.env`.

| Variable(s) | Container value / behavior |
|---|---|
| `AGENT_SERVICE_PORT` | `8000` |
| `REDIS_URL`, `REDIS_CHECKPOINT_URL`, `REDIS_SEMANTIC_CACHE_URL` | `redis://redis:6379/0`, `/1`, `/2` |
| `DATABASE_URL` | `postgresql+asyncpg://postgres:postgres@postgres:5432/llm_client` |
| `CHECKPOINT_BACKEND` | `redis_postgres` |
| `S3_ENDPOINT`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`, `S3_BUCKET` | `http://minio:9000`, MinIO root credentials, `llm-client-files` |
| `ENVIRONMENT`, `FORENSIC_STREAM_ENABLED`, `KMS_PROVIDER`, `PII_DETECTOR_ENABLED`, `OPERATIONAL_LOG_SINK` | `dev`, `false`, `local`, `false`, `stdout` |
| `MCP_SERVER_ENABLED`, `MCP_SERVER_TRANSPORT` | `${MCP_SERVER_ENABLED:-false}`, `${MCP_SERVER_TRANSPORT:-sse}` |
| `PG_TEXT_SEARCH_CONFIG` | `${PG_TEXT_SEARCH_CONFIG:-english}` |
| `VECTOR_STORE_KIND`, `EMBEDDING_PROVIDER`, `EMBEDDING_MODEL` | From `.env` with defaults `none`, `openai`, `text-embedding-3-small` |
| `RAG_RETRIEVAL_STRATEGY` | `${RAG_RETRIEVAL_STRATEGY:-hybrid}` |
| `LOCAL_EMBEDDING_MODEL`, `LOCAL_EMBEDDING_MODEL_DIR`, `LOCAL_EMBEDDING_DEVICE` | From `.env`/defaults, model dir `/app/models/bge-m3` |
| `CHROMA_PERSIST_DIR` | `/app/chroma_db` (mounted to `./chroma_db`) |
| `RERANKER_DEFAULT`, `RERANKER_NAME`, `RERANKER_MODEL_NAME`, `RERANKER_MODEL_DIR`, `RERANKER_DEVICE`, `RERANKER_MAX_LENGTH`, `RERANKER_BATCH_SIZE`, `RERANKER_FALLBACK_CHAIN`, `RERANKER_ENABLED`, `RERANKER_TOP_K` | From `.env`/defaults; model dir `/app/models/bge-reranker-base` |
| `COHERE_API_KEY`, `COHERE_RERANK_MODEL` | From `.env` with default model `rerank-multilingual-v3.0` |
| `TAVILY_API_KEY` | From `.env` |

Other Compose services also use `${PROMETHEUS_PORT:-9090}`, `${GRAFANA_PORT:-3000}`, `${GRAFANA_ADMIN_USER:-admin}`, `${GRAFANA_ADMIN_PASSWORD:-admin}`, `${SLACK_WEBHOOK_URL:-...}`, and `${AGENT_SERVICE_HOST_PORT:-8000}` for host port mapping.

## Validation rules

The settings layer fails fast at startup on inconsistent combinations; `RetrieverConfig` validates RAG weights/top-k separately when created.

| Rule | Behavior |
|---|---|
| `ENVIRONMENT` not in `dev`, `staging`, `prod` | Startup rejected. |
| `ENVIRONMENT=prod` and `FORENSIC_STREAM_ENABLED=false` | Startup rejected — forensic auditing is mandatory in production. |
| `ENVIRONMENT=prod` and `ADMIN_TOKEN` empty | Startup rejected. |
| `OPERATIONAL_LOG_SINK` not in `stdout`, `loki`, `elk` | Startup rejected. |
| `KMS_PROVIDER` not in `vault`, `local` | Startup rejected. `local` is test/dev only, not blocked by validator but insecure for production. |
| `LLM_PROVIDER` not one of the supported names | Startup rejected; accepted names are normalized to uppercase. |
| `LLM_PROVIDER=openai` without `OPENAI_API_KEY` | Startup rejected. |
| `LLM_PROVIDER=custom-openai` without key, base URL, or model | Startup rejected. |
| `LLM_PROVIDER=zai` without `ZAI_API_KEY` | Startup rejected. |
| `ORYA_PROXY_URL` set with ZAI but no `ORYA_PROXY_KEY` or invalid scheme | Startup rejected. |
| `TAVILY_SEARCH_DEPTH` not `basic`/`advanced`; timeout/snippet size <= 0; `TAVILY_API_URL` empty | Startup rejected. |
| `LLM_INVOKE_TIMEOUT_SECONDS <= 0` | Startup rejected. |
| `CHECKPOINT_BACKEND` not in `redis_postgres`, `redis_only`, `postgres_only` | Startup rejected. |
| `SEMANTIC_CACHE_ENABLED=true` with empty `REDIS_SEMANTIC_CACHE_URL`, or URL DB index 0/1 | Startup rejected; semantic cache must use a separate DB (default 2). |
| `TOOLS_ENABLED` invalid format / `web_search` without `TAVILY_API_KEY` | Startup rejected; invalid comma/JSON values raise, unknown names in request overrides are ignored. |
| `web_search` in effective tools without `TAVILY_API_KEY` | Validation error (and start script reports a clear error). |
| `EMBEDDING_PROVIDER` not in `openai`, `custom-openai`, `zai`, `local`, `none` | Startup rejected. Cloud provider credentials are checked at factory time with local fallback. |
| `FACTS_EXTRACTION_ENABLED=true` with unsupported extractor/embedding model, non-positive max facts, or invalid dimension | Startup rejected. |
| Router policy not one of the four policies; cost-guard/circuit-breaker threshold not in (0, 1]; budget <= 0; traffic percent outside 0-100 | Startup rejected. |
| `MCP_SERVER_TRANSPORT` not `sse`/`websocket` | Startup rejected. |
| `ACCESS_LOG_INGEST_ENABLED=true` without forensic stream, or poll interval < 60 | Startup rejected. |
| `RAG_BM25_WEIGHT`/`RAG_VECTOR_WEIGHT` not strictly between 0 and 1, or sum != 1.0 | `RetrieverConfig` validation error. |
| `RERANKER_FALLBACK_CHAIN` empty list, > 3 entries, or blank names | `RetrieverConfig` validation error. |
| Any `VECTOR_TOP_K`/`BM25_TOP_K`/`HYBRID_TOP_K`/`RERANKER_TOP_K` <= 0 | `RetrieverConfig` validation error. |

## Current wiring notes

These notes reflect the implementation in this revision and are important when tuning production behavior:

- **Agent retrieval and `user_id`.** `RagPipeline.retrieve(..., user_id=...)` supports BM25 filtering when a non-empty user id is passed, but the current `rag_query` tool and `rag_retriever` node call the pipeline without forwarding the session `user_id`. Agent-based queries therefore search across all documents. Direct pipeline callers can pass `user_id`; vector search has no metadata filter in either path.
- **Language/fuzzy search.** Migration-generated `search_vector` expressions use `'english'`; `BM25IndexBuilder` stores `PG_TEXT_SEARCH_CONFIG` but the query retriever is constructed with the default `english` text config in the pipeline factory. `PG_FUZZY_MATCHING_ENABLED` is declared but not passed to the retriever factory. Changing only these env vars will not fully enable another language or fuzzy search; add the corresponding migration/factory wiring and re-index.
- **Per-leg BM25 count.** `HybridRetriever` defaults both the vector and BM25 legs to `VECTOR_TOP_K` when no explicit per-strategy value is supplied; `BM25_TOP_K` is not used by the pipeline's hybrid call path currently.
- **Unused/soft parameters.** `VECTOR_SCORE_THRESHOLD` is not applied by `create_vector_retriever`; `SEMANTIC_CACHE_MAX_ENTRIES` is a soft cap backed by Redis eviction; `SEMANTIC_CACHE_INVALIDATION_TIMEOUT_SECONDS` is a target budget not enforced by a timer; `COHERE_MONTHLY_BUDGET` is not checked by the adapter; `PILOT_*` values are consumed only by the pilot script.
- **Semantic cache and facts clients.** `get_semantic_cache()` constructs `OpenAIEmbeddings(model=FACTS_EMBEDDING_MODEL)` and `FactsExtractor` constructs `ChatOpenAI`/`OpenAIEmbeddings` with `OPENAI_API_KEY`. Both features therefore expect OpenAI credentials even if `LLM_PROVIDER` is something else. The semantic cache also requires referenced document IDs in retrieved chunks; current RAG output exposes `source_uri` and previews, so verify cache behavior with `scripts/probe_semantic_cache.py`. Facts are stored/indexed in `documents_facts` but the default `RagPipeline` does not query that table yet.
- **Timeout field.** `LLM_INVOKE_TIMEOUT_SECONDS` is validated and passed to graph builders, while the current planner/tool/retrieval helper calls still use the module constant `DEFAULT_LLM_INVOKE_TIMEOUT_S = 120.0` in `agent/graph.py`. Treat 120 s as the effective default timeout in this revision.
- **Vector deletion.** `DELETE /documents/{id}` reliably removes the PostgreSQL row/facts/cache references, but vector chunk cleanup in that endpoint is best-effort/placeholder in this revision. Reconcile or rebuild vector collections after deletes if you use Chroma/pgvector.
- **Ollama.** `LLM_PROVIDER=ollama` passes settings validation, but `LLMProviderFactory.create` raises `NotImplementedError` for Ollama; the simple chat path falls back to a placeholder response. Use the ReAct pilot or another provider for real completions.

## Test-only & internal variables

These are not user configuration knobs; documented for completeness.

| Variable | Default | Description |
|---|---|---|
| `PYTEST_CURRENT_TEST` | unset | Pytest-internal marker; `kms_provider` treats its presence (or running under pytest) as a test context for local KMS behavior. Do not set manually. |

## Related documentation

- [Analytics README](analytics/README.md) — RAG, corporate corpus onboarding, evaluation, hybrid/agent scenarios, troubleshooting
- [Root README](README.md) — overview and quick start
- [Full documentation](docs/README.md) — architecture, startup/stop, API, CI, FAQ
- [`.env.example`](.env.example) — annotated local template
- [ORYA_PROXY_CONFIG.md](ORYA_PROXY_CONFIG.md) — OryaSecurity proxy setup for ZAI
- [Source settings](src/llm_client/config.py) · [RAG config](src/llm_client/rag/config.py) · [Agent service](src/llm_client/agent/service.py)
