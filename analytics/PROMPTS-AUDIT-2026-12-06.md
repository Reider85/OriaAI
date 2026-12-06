# Попромптный аудит реализации — сверка \*PROMPTS.md с исходным кодом

| Атрибут | Значение |
|---|---|
| Дата аудита | 2026-12-06 |
| База сверки | `main` @ `ee0af38` |
| Охват | `MVP-PROMPTS.md` (27), `ALPHA-PROMPTS.md` (36), `BETA-PROMPTS.md` (37), `UI-PROMPTS.md` (11), `AG-PROMPTS.md` (5) — **116 промптов** |
| Метод | Для каждого промпта — поиск фактической реализации в `src/llm_client/**`, `docker-compose.yml`, `redis/`, `.github/workflows/`, `migrations/`, `ops/`, `scripts/`, `tests/` |

**Статусы**: `OK` — реализовано; `PARTIAL` — реализовано частично / с отклонениями от промпта; `MISSING` — в коде не найдено.

**Как пользоваться**: каждая таблица ниже — готовый раздел `## 0.1 Статус реализации (аудит кода от 2026-12-06)` для вставки в соответствующий `*PROMPTS.md` сразу после таблицы-шапки документа.

---

## 1. MVP-PROMPTS.md — Phase 1 (27 промптов)

**Итог: 26 OK · 1 PARTIAL (F-4) · 0 MISSING**

| Промпт | Статус | Где в коде | Комментарий |
|---|---|---|---|
| A-1 | OK | `docker-compose.yml` (redis:7-alpine + AOF + healthcheck), `redis/redis.conf` (DB0/DB1/DB2) | Хост-порт **6380**, не 6379; healthcheck `redis-cli -n 2 PING` |
| A-2 | OK | `docker-compose.yml` (minio + minio-init, бакеты `llm-client-files` / `llm-client-forensic`, ILM 30/90 дн.) | Образ **bitnamilegacy/minio:2025.7.23-debian-12-r5**, не `minio/minio:latest` |
| A-3 | OK | vault + vault-init, `ops/vault/policies/forensic-encryptor.hcl` | Ключ **type=aes256-gcm96** (типа `aes256-gcm` в Vault transit не существует) |
| B-1 | OK | `transport/{endpoint,cancel,subscriber,publisher}.py` + `agent/graph.py` (is_cancelled между нодами) | |
| B-2 | OK | `storage/s3.py` (S3CompatibleStorage) | Мержился с E-2 сразу: feature-flag STORAGE_BACKEND как отдельный этап не существовал (снапшот-тег `mvp-B-2-snapshot`) |
| B-3 | OK | `agent/cycle_detection.py` (compute_state_delta + IterationMonitor, env `CYCLE_DETECTION_*`) | |
| C-1 | OK | `transport/cancel.py` (CancellationToken + Registry) | |
| C-2 | OK | `transport/endpoint.py`: POST /sessions/{id}/cancel | 202/404/409 + **422** на невалидный reason; причина `hidden` добавлена |
| C-3 | OK | `transport/publisher.py` (канал `session:{id}:cancel`, UTC 'Z', PublishError) | Retry 1/2/4/8 мс (промпт: до 16 мс) |
| C-4 | OK | `transport/subscriber.py` + `agent/service.py` + `transport/runtime_context.py` | Cancel шире промпта: in-flight прерывание внутри нод (`invoke_with_cancel`, `token.on_cancel` → `task.cancel()`) |
| C-5 | OK | `ui/auto_cancel.py` | sendBeacon + fetch keepalive, debounce 5000 мс, ручная кнопка Stop |
| C-6 | OK | `agent/service.py` `_on_cancel_event` → ForensicStreamWriter | Тест `test_cancel_forensic_logging.py` |
| D-1 | OK | `security/pii_detector.py` | Presidio + regex `EMP-\d{6}`, `PRJ-[A-Z]{3}-\d{4}`; mask() → `[{TYPE}]` |
| D-2 | OK | `observability/operational_writer.py` | Stdout/Loki/ELK sinks, батч-флаш |
| D-3 | OK | `observability/forensic_writer.py` | Батч 500 мс / 50 событий, префикс `forensic/YYYY/MM/DD/`, retention 90 дн. (ILM), ForensicWriteError fail-fast |
| D-4 | OK | `observability/kms_provider.py` | KMSKeyProvider ABC, VaultTransitKeyProvider, LocalDevKeyProvider, EncryptedPayload |
| D-5 | OK | `migrations/005_add_pii_score_to_messages.sql` + alembic `versions/005_*`, `security/pii_metadata.py`, `agent/message_store.py` | `pii_entities` — только `{type, start, end}` |
| D-6 | OK | `config.py` | Prod fail-fast `FORENSIC_STREAM_ENABLED=false` (ValueError), warn при disabled |
| E-1 | OK | `storage/s3.py` | aiobotocore, multipart >5 МБ, retry 3×, get_stream |
| E-2 | OK | `storage/factory.py` (S3-only) | `rg "LocalFileStorage\|STORAGE_BACKEND" src/` → 0 совпадений |
| E-3 | OK | `tests/conftest.py` (InMemoryFileStorage) | Fixture `file_storage` |
| E-4 | OK | `observability/access_log_ingestor.py` | Poll 300 с, префикс `_access_logs/`, `S3_ACCESS_LOG_ALLOWLIST`, webhook-алерт |
| F-1 | OK | `tests/staging_load/test_cancel_latency.py` + `k6_cancel_latency.js` | Активация через `RUN_STAGING_LOAD=1` |
| F-2 | OK | `tests/unit/test_pii_leak_audit.py` | CI job `lint-and-unit` |
| F-3 | OK | `tests/integration/test_filestorage_parity.py` (+ `test_minio_storage` / lifecycle) | |
| F-4 | PARTIAL | `.github/workflows/phase1-ci.yml`, `phase1-nightly.yml` существуют | **Push-триггер сломан: `branches: ain]` вместо `[main]`** — push в main CI не запускает; nightly 02:00 UTC, не 03:00 |
| G-1 | OK | `analytics/ARCHITECT.md` §7/§8 | ADR-013/014 добавлены; C-4/C-11/C-15 [RESOLVED]; Q-2/Q-4 закрыты |
| G-2 | OK | `ops/grafana/dashboards/Architecture/idealidad.json` (4 панели), `observability/idealidad.py`, `scripts/collect_idealidad_metrics.py`, provisioning `alerting/rules.yml` → Slack | |

### Реализовано в коде, но не отражено в README (Phase 1)

1. Раздел «Phase 1 infra» (требование A-1 п.6) — отсутствует; инфра размазана по Quick Start / Services & Ports / Smoke checks.
2. Smoke-чек pub/sub round-trip (`redis-cli SUBSCRIBE test` + `PUBLISH test hello`) — в README нет нигде.
3. Раздел «Local dev without Vault» (D-6 п.5) — отсутствует как раздел.
4. «Phase 1 KMS» с CLI-примером encrypt/decrypt round-trip (A-3 п.5) — в README только `vault status`.
5. SQL-аналитика PII (D-5 п.5) — запрос в `ops/pii_analytics.sql`, но в README сам SQL не приведён.

---

## 2. ALPHA-PROMPTS.md — Phase 2 (36 промптов)

**Итог: 34 OK · 2 PARTIAL (C-3, F-2) · 0 MISSING**

| Промпт | Статус | Где в коде | Комментарий |
|---|---|---|---|
| A-1 Redis WAL | OK | `redis/redis.conf`, `docker-compose.yml`, `REDIS_CHECKPOINT_URL/TTL` | `allkeys-lru` вместо `noeviction` — superseded ADR-011 (Phase 3) |
| A-2 bge-reranker setup | OK | `scripts/download_bge_reranker.py`, `RERANKER_MODEL_*`, volume `./models`, HF-cache в `phase2-nightly.yml` | |
| A-3 tsvector + GIN | OK | `migrations/versions/007_add_tsvector_to_documents.py` + `008_fix_*` (GENERATED ALWAYS STORED, pg_trgm, CONCURRENTLY) | `idx_documents_ts_rank` не создан (SQL промпта был некорректен) |
| B-1 RedisCheckpointer | OK | `orchestration/checkpointers/redis_checkpointer.py` (BaseCheckpointSaver, TTL 86400) | |
| B-2 PostgresCheckpointer | OK | `postgres_checkpointer.py` (batched upsert, buffer, backpressure, panic mode) | |
| B-3 RedisPostgresCheckpointer | OK | `composite.py`, `factory.py`, `metrics.py` | Env `CHECKPOINT_BACKEND=redis_postgres\|redis_only\|postgres_only` |
| B-4 flusher | OK | `start_flush_loop()` / `stop_flush_loop()`, adaptive interval, N-триггер | |
| B-5 recovery | OK | `composite.py::recover()` (snapshot PG + replay Redis) | |
| B-6 latency/durability | OK | `tests/staging_load/test_checkpoint_{latency,recovery,durability}.py`, `scripts/track_checkpoint_latency.py` | |
| C-1 Reranker/Registry | OK | `rag/rerankers/base.py`, `registry.py`, `identity.py`, entry-points в `pyproject.toml` | `get_default()` fallback **identity**, не bge; двойной env (`RERANKER_NAME` + `RERANKER_DEFAULT`) |
| C-2 BgeRerankerAdapter | OK | `rerankers/bge.py` (lazy load, `asyncio.to_thread`) | |
| C-3 CohereRerankAdapter | PARTIAL | `rerankers/cohere.py` есть | `COHERE_MONTHLY_BUDGET` объявлен в `.env.example`, но budget-логика (80%-алерт) в коде не подключена |
| C-4 pipeline integration | OK | `rag/pipeline.py::rerank_after_fusion`, `RetrieverConfig.reranker_*`, `RERANKER_ENABLED` | |
| C-5 fallback chain | OK | `rerankers/chain.py` | Env **`RERANKER_FALLBACK_CHAIN`** (промпт писал `RERANKER_CHAIN`) |
| C-6 A/B framework | OK | `rag/eval/` (RAGEvaluator, recall@5), `datasets/rag_eval/phase2_eval.jsonl` (90 вопросов), `scripts/ab_test_reranker.py` (PASS: ≥15%, <100 мс) | |
| D-1 retrieval_strategy | OK | `rag/config.py` (enum, default HYBRID) | Невалидные weights → ValueError (промпт: warn + нормализация) |
| D-2 BM25IndexBuilder | OK | `rag/indexing/bm25_indexer.py`, `hybrid_indexer.py` (`asyncio.gather`) | |
| D-3 BM25Retriever | OK | `rag/retrieval/bm25_queries.py` (websearch_to_tsquery, ts_rank, ts_headline, fuzzy), `bm25_retriever.py` | |
| D-4 HybridRetriever | OK | `rag/retrieval/hybrid_retriever.py` (parallel, partial-failure) | |
| D-5 RRF fusion | OK | `rag/retrieval/fusion.py` (k=60, weights, dedup, metrics-вариант) | |
| D-6 A/B exact-term | OK | `scripts/ab_test_hybrid_rag.py` (sku/error_code ≥40%, employee_id ≥25%, <50%) | |
| G-1 tool-call preview | OK | `ui/client.py::render_tool_call`, `ui/streamlit_client.py`, `ui/render.py::handle_tool_event` + `@st.fragment` | |
| G-2 RAG citations | OK | `ui/render.py::render_rag_citations` / `_render_citation_card` | |
| G-3 web search panel | OK | `ui/render.py::render_web_search_results` / `_render_web_result_card` | |
| G-4 settings panel | OK | `ui/render.py::render_settings_panel`, `ui/app.py`, `TOOLS_ENABLED` + fail-fast `TAVILY_API_KEY` | |
| H-1 web_search (AG-5) | OK | `agent/tools/web_search.py`, `tavily_*` в `config.py` + валидация | |
| H-2 rag_query (AG-6) | OK | `agent/tools/rag_query.py`, `rag/pipeline.py`, `pipeline_singleton.py`, `graph.py::_rag_retriever_node` | |
| H-3 graph integration | OK | `agent/graph.py::build_agent_graph` (3-exit route_after_planner), `agent/service.py`: POST/DELETE/PUT `/documents` | |
| H-4 SSE tool events | OK | `agent/service.py`: tool_call / tool_result / retrieved_docs, `_build_tool_result_preview`, `_build_retrieved_docs_payload` | |
| E-1..E-4 staging-тесты | OK | `tests/staging_load/*` + jobs в phase2-ci / phase2-nightly | |
| E-5 CI pipeline | OK | `.github/workflows/phase2-ci.yml` (11 jobs), `phase2-nightly.yml` (10 jobs); `Makefile ci-local-quick/staging` + `scripts/ci-local-quick.ps1/.sh`, `ci-local-staging.ps1/.sh` | |
| F-1 ARCHITECT.md update | OK | `analytics/ARCHITECT.md` changelog v1.3.0 (ADR-010/017/020, C-2/C-6) | |
| F-2 Grafana dashboard | PARTIAL | `ops/grafana/dashboards/Architecture/{checkpoint-latency,checkpoint-recovery,hybrid-recall,idealidad}.json`, job `idealidad-metric` | Структура «Panel 5/6/7» с ratio-аннотациями 1.5/2.0/∞ воспроизведена частично |

Дополнительно подтверждено: LLM-провайдеры `openai / anthropic / ollama / custom-openai / zai` в `agent/provider.py` (LLMProviderFactory + fail-fast валидация в `config.py`).

### Реализовано в коде, но не отражено в README (Phase 2)

1. A/B-критерий ADR-020 (exact-term ≥30%, latency <50% relative) — в README только критерий ADR-017 (recall@5 ≥15%, <100 мс).
2. Пер-провайдерные env: `CUSTOM_OPENAI_*`, `ZAI_*`, `ANTHROPIC_*` и правила fail-fast — нет в таблице конфигурации README.
3. RAG/reranker env: `RAG_RETRIEVAL_STRATEGY`, `RAG_BM25_WEIGHT`, `RAG_VECTOR_WEIGHT`, `RAG_HYBRID_TOP_K`, `RERANKER_NAME/DEFAULT/ENABLED/TOP_K/FALLBACK_CHAIN`, `COHERE_*` — нет в README.
4. `CHECKPOINT_BACKEND`, `TAVILY_API_KEY/SEARCH_DEPTH/TIMEOUT/SNIPPET_MAX_CHARS` — нет в README.

---

## 3. BETA-PROMPTS.md — Phase 3 (37 промптов)

**Итог: 37 OK (34 чисто; C-6/E-2/E-3 — с операционными оговорками) · 0 MISSING**

| Блок | Статус | Где в коде |
|---|---|---|
| A-1..A-3 (Redis DB 2 / exporter / миграция 009) | OK | `redis/redis.conf` (`maxmemory 1gb`, `allkeys-lru`, `appendonly yes` + `everysec`, `save ""`), healthcheck `redis-cli -n 2 PING`, `REDIS_SEMANTIC_CACHE_URL=…/2`, `scripts/verify_redis_db2.py`; `observability/llm_metrics.py` (LLM_CALLS/TOKENS/COST_TOTAL, LLM_LATENCY, gauge `llm_error_rate_5m`), `scripts/circuit_breaker_metrics_collector.py`, `ops/prometheus/prometheus.yml`; `migrations/versions/009_create_documents_facts.py` |
| B-1..B-7 (ADR-011 semantic cache) | OK | `rag/semantic_cache.py` (cosine >0.92, TTL 24h, DB 2), `rag/indexing/facts_extractor.py`, `rag/cache_invalidator.py`, `rag/cache_aware_llm.py`; wire в `agent/graph.py` ~473–486; `scripts/ab_test_semantic_cache.py` + датасет; `tests/integration/test_stale_answer_guard.py` |
| C-1..C-7 (ADR-015 LLM Router) | OK | `agent/model_cost_table.py` + `config/model_costs.yaml` (`_COST_PER_1M` удалён), `agent/router.py` (4 политики, shadow, 70/30), `agent/cost_guard.py` (0.8), `agent/circuit_breaker.py` (читает gauge), `provider.py` case `anthropic` → ChatAnthropic (ollama — Phase 4 stub by design), `docs/migration_adr_005_to_015.md`, `observability/router_metrics_logger.py` (`event_type: router_decision`) |
| D-1..D-6 (ADR-016 tool calling) | OK | `agent/capability_matrix.py` + `config/model_capabilities.yaml`, `agent/tool_calling_mode.py` (NATIVE/REACT/HYBRID), `agent/tool_calling_adapter.py`, `agent/react_prompt_builder.py`, wire в `graph.py` ~488–516, `scripts/pilot_ollama_react.py` + `docs/adr_016_pilot.md` |
| H-1..H-4 (ADR-004 preview: MCP server) | OK | `mcp/server.py` (`/mcp/tools`, `/mcp/call`, SSE), mount в `service.py` при `mcp_server_enabled`, `mcp/tool_registry.py` + `exposed_tools.py` (4 tools), `mcp/sse_transport.py`, `scripts/probe_mcp_server.py` |
| G-1..G-3 (UI) | OK | `ui/render.py:607/650/689` + unit-тесты на каждую |
| E-1..E-5 (тесты/CI) | OK | `.github/workflows/phase3-nightly.yml` (job `phase3-adr011-staging` + Slack), `scripts/ci-local-staging.sh` шаги E-1..E-4 |
| F-1..F-2 (доки/дашборд) | OK | `ARCHITECT.md` v1.4.0 (ADR-011/015/016 Approved, C-6/C-7/C-9 RESOLVED, Q-5 CLOSED); `ops/grafana/dashboards/Phase 3/llm-cost-router.json` + unit-тест дашборда |

Оговорки (не отсутствие, а операционная фаза): C-6 cutover в Step 1 shadow (`LLM_ROUTER_ENABLED` default False); E-2/E-3 полные пилоты — manual/внешний cron по замыслу промптов; `ollama` provider — намеренный Phase 4 stub; `mcp_server_enabled` default False (preview-флаг).

### Реализовано в коде, но не отражено в README (Phase 3)

1. Phase 3-модули не упомянуты в «Project Structure»: `agent/router.py`, `cost_guard.py`, `circuit_breaker.py`, `capability_matrix.py`, `tool_calling_adapter.py`, `tool_calling_mode.py`, `react_prompt_builder.py`, `model_cost_table.py`; `rag/semantic_cache.py`, `cache_aware_llm.py`, `cache_invalidator.py`, `indexing/facts_extractor.py`; `observability/llm_metrics.py`, `router_metrics_logger.py`.
2. `mcp/` в README описан как «MCP-style orchestration primitives» — фактически это **MCP Server (preview)**: `/mcp/tools`, `/mcp/call`, SSE-транспорт.
3. `config/model_capabilities.yaml` / `config/model_costs.yaml` не описаны (README: «Runtime configuration templates»).
4. Миграция `009_create_documents_facts.py` и Grafana-дашборд `ops/grafana/dashboards/Phase 3/llm-cost-router.json` не упомянуты.
5. В README нет ни одного вхождения `LLMRouter` / `semantic_cache` / `tool_calling_adapter` / `circuit_breaker` (ADR-таблица упоминает только pilot-доки).
6. Redis DB 2 (semantic cache) не отражён в Services & Ports.

---

## 4. UI-PROMPTS.md (11 промптов)

**Итог: 7 OK · 3 PARTIAL (4, 8, 9, 11) · 1 MISSING (10)**

| Промпт | Статус | Где в коде | Комментарий |
|---|---|---|---|
| 1. Chat scaffold | OK | `ui/app.py`, `chat.py`, `session.py`, `render.py`, SSE-парсер, `?session_id=`, env-конфиг; тесты `test_ui_chat` / `test_ui_session` | Нет сервиса `ui` в `docker-compose.yml` (критерий §13.1); debug-print'ы в app.py |
| 2. Sidebar | OK | `ui/sidebar.py`, sessions_registry, first_prompt[:30] | Сверх промпта: кнопка «Clear context» (DELETE /context) |
| 3. Артефакты | OK | `render_artifact_buttons`, fast md/txt, 404 → warning, slow 503 → disabled + Retry; буфер `artifact_ready` | |
| 4. Статус LLM-вызова | PARTIAL | `render_status_badge` (streaming/cancelled/error + expander) | Нет таймаута 60 с «Timeout (no response)»; транспортные ошибки → «Unknown status: transport» |
| 5. PII badge | OK | `render_pii_badge`, env-пороги, tooltip, live-слот `st.empty` (`update_pii_badge`), только для user | |
| 6. UIClient ABC | OK | `client.py` + `get_ui_client` + `UI_BACKEND` → NotImplementedError; `types.py` | 7 abstract-методов вместо 4 (+render_user_message, render_tool_call, render_streaming_fragment) |
| 7. StreamlitClient | OK | `streamlit_client.py`, префикс `streamlit_client_`, key per session | Буфер + `st.empty()` |
| 8. Refactor pass | PARTIAL | app.py через client.*, маркеры «Streamlit-specific» | DoD-grep = 2, а не 0 (`st.download_button` в render.py:108,117 без маркера) |
| 9. @st.fragment chat | PARTIAL | `render_streaming_fragment` в `@st.fragment` | `render_chat_fragment` реализован, но не используется (история рендерится вне фрагмента) |
| 10. @st.fragment sidebar | MISSING | `render_sidebar_fragment` отсутствует | `render_sidebar` без фрагмента |
| 11. Бенчмарк | PARTIAL | `scripts/ui_latency_benchmark.py` + `ui_latency_report.json` | `UI3_ENABLED` читается только скриптом (src/ не ветвит fragments); нет nightly CI и метрики Prometheus; отчёт: ratio 0.99, decision **«rejected»** |

### Реализовано в коде, но не отражено в UI-документации

1. `auto_cancel.py` (UI-watcher C-5 + кнопка Stop) — в UI-PROMPTS.md отсутствует целиком (живёт только в MVP-PROMPTS C-5).
2. Tool-превью G-1..G-3 (SSE `tool_call`/`tool_result`/`retrieved_docs`, RAG citations, web search results) — вне карты UI-промптов.
3. Settings-панель G-4 (`render_settings_panel`: tools_enabled, retrieval_strategy, reranker, top_k, max_results, router_policy, tool_calling_mode, mcp_server_enabled → POST /chat settings).
4. Кнопка «Clear context» + `DELETE /sessions/{id}/context`; bugfix `reset_streaming_state`.

---

## 5. AG-PROMPTS.md (5 промптов)

**Итог: 4 OK · 1 PARTIAL (AG-2) · 0 MISSING**

| Промпт | Статус | Где в коде | Комментарий |
|---|---|---|---|
| AG-0 scaffold agent-service | OK | `agent/service.py::create_agent_app()` (FastAPI :476, `GET /health` :515, `POST /sessions/{id}/chat` 202 :581, `GET /sessions/{id}/stream` :980), `agent/__main__.py`, docker-compose `agent-service` :170 (:8000), `.env.example:162–167` | uvicorn host 0.0.0.0 (нужен для docker port-mapping, промпт: 127.0.0.1); сервис вырос сверх промпта: `/metrics`, `/admin/cost-guard/*`, `/documents`, `DELETE /sessions/{id}/context` |
| AG-1 LangGraph graph | OK | `agent/graph.py` (AgentState :139, build_agent_graph :421, planner/final_answer + tool_executor/rag_retriever, cancel-выход в END :556–561, IterationMonitor :564), тесты `agent/test_graph.py` (~40) + `tests/unit/test_graph_cancel_inflight.py` | `streaming_tokens`-буфер НЕ введён (стриминг через `graph.astream`-чанки); `max_iterations` захардкожен 10 в service.py (нет `Settings.max_iterations`); checkpointer уже подключён (Phase 2, не stateless Phase 1) |
| AG-2 LLMProviderFactory | PARTIAL | `agent/provider.py::create` (:217) — openai/CUSTOM-OPENAI/ZAI; `ollama` → NotImplementedError("Phase 4 (ADR-016)"); unknown → ValueError; TokenUsageTracker (:38) → operational + Prometheus + CostGuard + circuit breaker; `config.py:83–96`, fail-fast OPENAI_API_KEY (:177); тесты `test_provider.py` (25) | **anthropic РЕАЛИЗОВАН** (Phase 3 ADR-015), а не stub как в промпте; добавлены CUSTOM-OPENAI/ZAI (+OryaSecurity proxy); retry — tenacity на `TimeoutError/ConnectionError/OSError`, НЕ на 429/500/503, и не обёрнут вокруг `llm.ainvoke/astream` |
| AG-3 SSE event protocol | OK | `service.py::format_sse_event` (:103), `format_metadata_payload` (:135, только type/start/end), `_stream_generator` (:1605): metadata → token×N → tool_call/tool_result/artifact_ready/retrieved_docs → ровно один терминальный cancelled/error/done; heartbeat 15 с (:67); тесты `tests/unit/test_sse.py` (58) | Сверх промпта: события tool_call/tool_result/retrieved_docs (H-4); cancelled <200 мс |
| AG-4 file_export + artifacts | OK | `agent/tools/file_export.py` (@tool, 7 форматов, fast md/txt, slow path `sleep(2)` + placeholder + `status="generating"`, `sanitize_filename`), `agent/artifacts.py`, `service.py GET /artifacts/{id}` (:1016: 200/404/503), тесты `test_file_export.py` (19) | + `web_search`/`rag_query`; bind_tools через ToolCallingAdapter (NATIVE/REACT/HYBRID) |

### Реализовано в коде, но не отражено в AG-PROMPTS.md

1. MCP-подсистема: `src/llm_client/mcp/` (server.py, tool_registry.py, sse_transport.py, agent_run.py, exposed_tools.py).
2. Checkpointers Phase 2: `orchestration/checkpointers/` (redis/postgres/composite + factory + metrics) — подключены к `build_agent_graph`.
3. Phase 3 routing: `agent/router.py` (LLMRouter + RoutingPolicy + shadow mode, ADR-015), `cost_guard.py`, `circuit_breaker.py`, `capability_matrix.py`, `model_cost_table.py`, `react_prompt_builder.py`, `tool_calling_adapter/mode.py`.
4. RAG: `rag/pipeline_singleton`, semantic cache (`CacheAwareLLMClient`), tool `rag_query`, SSE `retrieved_docs`.
5. Персистентность: `agent/message_store.py` (PG users/sessions/messages + PII-колонки), `/documents` ingest/update/delete (ADR-020 facts).
6. Observability: `/metrics` Prometheus (F-2), `observability/llm_metrics.py`.
7. Провайдеры CUSTOM-OPENAI, ZAI (+OryaSecurity reverse proxy); runtime-контекст сессий (`transport/runtime_context.py`); `DELETE /sessions/{id}/context`.

---

## 6. Сводка: заявлено в документах, но отсутствует или расходится в коде

1. **`.github/workflows/phase1-ci.yml`: push-триггер сломан** — `branches: ain]` вместо `branches: [main]`; push в main CI не запускает (работает только pull_request).
2. `max_iterations` захардкожен 10 в `agent/service.py` — `Settings.max_iterations` не существует.
3. Retry-декоратор провайдера ловит `TimeoutError/ConnectionError/OSError`, а не 429/500/503, и не обёрнут вокруг `llm.ainvoke/astream`.
4. `AgentState.streaming_tokens` + planner на `llm.astream()` не реализованы (стриминг через `graph.astream`-чанки).
5. `RERANKER_CHAIN` → фактически `RERANKER_FALLBACK_CHAIN`; `RERANKER_DEFAULT` fallback = `identity`, не `bge`.
6. `COHERE_MONTHLY_BUDGET` не подключён к cost-tracking.
7. anthropic-стаб в шапке BETA-PROMPTS («Предусловие») устарел — `ChatAnthropic` реализован (стаб теперь ollama).
8. UI: нет сервиса `ui` в docker-compose.yml; `render_sidebar_fragment` отсутствует; таймаут 60 с «Timeout (no response)» не реализован; `UI3_ENABLED` в src/ не ветвит fragments; nightly CI бенчмарка и метрика `llm_client_ui_token_fps` отсутствуют; бенчмарк-отчёт: decision «rejected», откат не выполнен.
9. Тест `test_sse.py` живёт в `tests/unit/`, а не в `src/llm_client/agent/` (как писал AG-3).

## 7. Сводка: реализовано в коде, но не отражено в документации

1. Env-переменные в README: `CHECKPOINT_BACKEND`, `RAG_RETRIEVAL_STRATEGY`, `RAG_BM25_WEIGHT`, `RAG_VECTOR_WEIGHT`, `RAG_HYBRID_TOP_K`, `RERANKER_NAME/DEFAULT/ENABLED/TOP_K/FALLBACK_CHAIN`, `COHERE_*`, `TAVILY_API_KEY/SEARCH_DEPTH/TIMEOUT/SNIPPET_MAX_CHARS`, `CUSTOM_OPENAI_*`, `ZAI_*`, `ANTHROPIC_*`, `TOOLS_ENABLED`, `MCP_SERVER_ENABLED`.
2. ADR-020 A/B-критерий (exact-term ≥30%, latency <50% relative) — в README только ADR-017.
3. Phase 3-модули (router, cost_guard, circuit_breaker, capability_matrix, tool_calling_adapter/mode, react_prompt_builder, model_cost_table; semantic_cache, cache_aware_llm, cache_invalidator, facts_extractor; llm_metrics, router_metrics_logger) — в Project Structure не упомянуты.
4. MCP Server (preview): `/mcp/tools`, `/mcp/call`, SSE — README описывает `mcp/` как «orchestration primitives».
5. Redis DB 2 (semantic cache) — не отражён в Services & Ports.
6. Миграция `009_create_documents_facts.py`, Grafana-дашборд `Phase 3/llm-cost-router.json`, `config/model_costs.yaml`, `config/model_capabilities.yaml` — не упомянуты.
7. UI: auto_cancel (C-5) + Stop, G-1..G-4 tool/settings панели, «Clear context» — вне README и карты UI-промптов.
8. Разделы README: «Local dev without Vault», «Phase 1 infra» smoke-чеки (pub/sub round-trip, KMS encrypt/decrypt round-trip), SQL-аналитика PII.

---

## 8. Связанные материалы

- Актуализированная схема архитектуры: [ARCHITECTURE-SCHEMA.md](ARCHITECTURE-SCHEMA.md)
- Полная документация: [README.md](README.md)
- Полные правки in-place (вставка §0.1 в каждый \*PROMPTS.md) подготовлены и готовы к применению — таблицы выше можно копировать в файлы как есть.
