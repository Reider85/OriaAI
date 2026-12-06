# Архитектурная схема OriaAI — актуализация по коду (v1.5.0)

| Атрибут | Значение |
|---|---|
| Версия | 1.5.0 |
| Дата | 2026-12-06 |
| База сверки | `main` @ `ee0af38` (попромптный аудит `*PROMPTS.md`, см. [PROMPTS-AUDIT-2026-12-06.md](PROMPTS-AUDIT-2026-12-06.md)) |
| Статус | Актуализированная схема; целевое место — §4.1 / §5 / §10 `ARCHITECT.md` |

> **Что изменилось относительно ARCHITECT.md v1.4.0**: ASCII-схема слоёв приведена к фактической структуре `src/llm_client/` (раньше использовались обезличенные слои и несуществующие пути — `main.py`, `llm/`, `persistence/`, `tools/` верхнего уровня); §4.1 «Контейнеры» дополнен фактическими host-портами docker-compose (Redis **6380**, PostgreSQL **5434→5432**, MinIO 9000/9001, Vault 8200, agent-service 8000, Prometheus 9090, Grafana 3000, idealidad-exporter 9101); уточнены два bucket MinIO, dual-stream logging, cancel plane, composite checkpointer и фактический статус провайдеров (anthropic реализован в Phase 3, ollama — Phase 4 stub).

---

## 1. Слои архитектуры (по фактическому коду)

Архитектура делится на 7 слоёв. Каждый слой имеет чётко определённую ответственность и зависит только от нижележащих слоёв (однонаправленная зависимость, onion/hexagonal).

```
+--------------------------------------------------------------------------+
| 1. Presentation Layer — src/llm_client/ui/                               |
|    app.py (Streamlit entrypoint), chat.py, session.py, sidebar.py,       |
|    render.py, client.py / streamlit_client.py (HTTP/SSE к agent-service),|
|    auto_cancel.py (stop-кнопка -> cancel plane)                          |
+--------------------------------------------------------------------------+
| 2. HTTP API / Transport Layer — api.py, transport/                       |
|    api.py (FastAPI, SSE-стрим статусов cancelled/error/done + heartbeat) |
|    transport/endpoint.py — POST /sessions/{id}/cancel (202, fire-and-    |
|      forget); publisher.py (CancelPublisher -> Redis DB 0 pub/sub);      |
|    subscriber.py (CancelSubscriber -> CancellationToken);                |
|    cancel.py (CancellationToken + CancellationTokenRegistry — между      |
|      нодами LangGraph); runtime_context.py (SessionRuntimeContext)       |
+--------------------------------------------------------------------------+
| 3. Orchestration Layer (LangGraph) — orchestration/, agent/              |
|    agent/graph.py (StateGraph + planner/tool_executor/rag_retriever/     |
|      mcp_invoker/final_answer), agent/service.py (lifespan, SSE),        |
|    agent/cycle_detection.py, agent/router.py (ADR-015),                  |
|    agent/cost_guard.py, agent/circuit_breaker.py,                        |
|    agent/capability_matrix.py, agent/tool_calling_adapter.py             |
|    Checkpointer: orchestration/checkpointers/composite.py —              |
|    RedisPostgresCheckpointer (Redis DB 1 hot WAL + PostgreSQL            |
|    read-through backup); redis_checkpointer / postgres_checkpointer      |
+--------------------------------------------------------------------------+
| 4. LLM Provider Layer — agent/provider.py                                |
|    LLMProviderFactory: openai | CUSTOM-OPENAI (любой OpenAI-compatible   |
|    endpoint) | ZAI (z.ai, glm-4.5) — реализованы;                        |
|    anthropic — Phase 3, ollama — Phase 4 (stub, NotImplementedError);    |
|    TokenUsageTracker (prompt/completion tokens, cost_estimate)           |
+--------------------------------------------------------------------------+
| 5. Tool Layer — agent/tools/, mcp/                                       |
|    web_search (Tavily), rag_query (RagPipeline),                         |
|    file_export (md/txt/pdf/docx/xlsx/odt);                               |
|    mcp/: client (stdio/SSE), server.py (MCP Server preview /mcp/*),      |
|    tool_registry.py, exposed_tools.py, agent_run.py                      |
+--------------------------------------------------------------------------+
| 6. RAG Layer — rag/                                                      |
|    pipeline.py — RagPipeline (retrieve -> rerank -> answer, singleton);  |
|    retrieval/: hybrid_retriever (BM25 tsvector + vector -> RRF fusion),  |
|      bm25_retriever, vector_store_factory (chroma|qdrant|pgvector);      |
|    rerankers/: bge (BAAI/bge-reranker-base) | cohere | identity + chain; |
|    semantic_cache.py (Redis DB 2), cache_aware_llm.py,                   |
|    indexing/facts_extractor.py (-> PostgreSQL documents_facts)           |
+--------------------------------------------------------------------------+
| 7. Persistence / Observability / Security                                |
|    storage/s3.py — S3CompatibleStorage (единственная реализация,         |
|      LocalFileStorage отсутствует); MinIO buckets: llm-client-files      |
|      (ILM 30d) + llm-client-forensic (ILM 90d);                          |
|    observability/: access_log_ingestor.py, operational_writer.py         |
|      (PII-masked через security/pii_detector.py -> stdout/Loki),         |
|      forensic_writer.py (AES-256-GCM через kms_provider.py ->            |
|      Vault transit -> bucket llm-client-forensic) — dual-stream logging; |
|      llm_metrics.py, error_rate_collector.py, idealidad.py               |
|    PostgreSQL 16 (sessions, files meta, pgvector + tsvector,             |
|      documents_facts); Redis DB 0 (cancel pub/sub) / DB 1                |
|      (checkpoint WAL) / DB 2 (semantic cache)                            |
+--------------------------------------------------------------------------+

Сервисы docker-compose (host-порты на 127.0.0.1):
  agent-service 8000 · PostgreSQL 5434->5432 (pgvector/pg16) · Redis 6380->6379
  (DB 0 = cancel pub/sub, DB 1 = checkpoint WAL, DB 2 = semantic cache)
  · MinIO 9000/9001 (buckets llm-client-files, llm-client-forensic)
  · Vault 8200 (dev-mode, transit engine: forensic-aes256-gcm)
  · Prometheus 9090 · Grafana 3000 · idealidad-exporter 9101
```

---

## 2. Контейнеры (docker-compose, фактические порты)

| Контейнер | Технология | Ответственность | API | Host-порт |
|---|---|---|---|---|
| `ui` | Streamlit 1.40 | Чат UI, история сессий, кнопки скачивания, auto_cancel (stop-кнопка) | HTTP (Streamlit runtime, не публикуется в compose) | — |
| `agent-service` | Python 3.11, LangGraph, LangChain, FastAPI (`llm_client.api` / `llm_client.agent`) | Оркестрация графа агента, tool calling loop, SSE streaming, cancel endpoint | HTTP / SSE | **8000** |
| `postgres` | PostgreSQL 16 (pgvector/pgvector:pg16) | Sessions, messages, files metadata, pgvector (RAG) + tsvector (BM25 ADR-020), `documents_facts` (Tier-1 facts cache, ADR-011, миграция 009), checkpoint read-through | SQL | **5434 → 5432** |
| `redis` | Redis 7 (alpine) | DB 0: cancel pub/sub (ADR-013) + cache/rate-limit; DB 1: checkpoint-WAL (ADR-010, composite RedisPostgresCheckpointer); DB 2: semantic answer cache `sem_cache:*` (ADR-011, TTL 24h, allkeys-lru) | RESP | **6380 → 6379** |
| `minio` | MinIO (S3-compatible) | Файловое хранилище: bucket `llm-client-files` (ILM 30d) + `llm-client-forensic` (ILM 90d, forensic-логи) | S3 API / Console | **9000 / 9001** |
| `vault` | HashiCorp Vault (dev-mode) | Transit engine `forensic-aes256-gcm` — AES-256-GCM шифрование forensic-потока (ADR-014, `kms_provider.py`) | HTTP API | **8200** |
| `prometheus` | Prometheus 2.53 | Скрейп `/metrics` agent-service и idealidad-exporter, retention 220d | HTTP | **9090** |
| `grafana` | Grafana 11.1 | Дашборды + unified alerting (Slack webhook) | HTTP | **3000** |
| `idealidad-exporter` | Python 3.12 + prometheus-client | Метрика идеальности (`scripts/collect_idealidad_metrics.py`, G-2) | HTTP /metrics | **9101** |
| `tool-layer` | Python модули (`agent/tools/`) | Реализация tools: `web_search`, `rag_query`, `file_export` | in-process | — |
| `qdrant` / `chroma` | Qdrant 1.10 / Chroma 0.5 | Vector store: prod / dev-alt (подключаются конфигом `VECTOR_STORE_KIND`, не публикуются в базовом compose) | HTTP | — |
| `worker`, `nginx` (prod) | Celery/RQ, Nginx | Фоновая генерация тяжёлых файлов; TLS termination (Phase 5+) | AMQP/HTTP | — |

---

## 3. Ключевые плоскости (по коду)

### Cancel plane (ADR-013)

```
Streamlit stop-кнопка / sendBeacon (auto_cancel.py, debounce 5s)
        │  POST /sessions/{id}/cancel  (reason: user_cancelled|tab_closed|hidden|timeout|system_error)
        ▼
transport/endpoint.py ── 202 Accepted (fire-and-forget); 404 — нет сессии; 409 — уже отменена; 422 — невалидный reason
        │  CancelPublisher.publish()
        ▼
Redis DB 0 pub/sub: канал session:{session_id}:cancel
        │  CancelSubscriber (transport/subscriber.py)
        ▼
CancellationTokenRegistry → token.cancel(reason)
        │  проверка между нодами LangGraph + in-flight прерывание (invoke_with_cancel, on_cancel → task.cancel())
        ▼
частичный ответ возвращается через SSE (<200 мс до события cancelled);
forensic-запись session_cancelled (agent/service.py _on_cancel_event → ForensicStreamWriter)
```

### Dual-stream logging (ADR-014)

| Поток | Обработка | Приёмник | Retention |
|---|---|---|---|
| Operational | PII-маскирование (`security/pii_detector.py`: Presidio + `EMP-\d{6}`, `PRJ-[A-Z]{3}-\d{4}`) | stdout / Loki / ELK (`operational_writer.py`) | 30 дней |
| Forensic | без маскирования, шифрование AES-256-GCM (`kms_provider.py` → Vault transit, ключ `forensic-aes256-gcm96`) | MinIO bucket `llm-client-forensic` (`forensic_writer.py`, префикс `forensic/YYYY/MM/DD/`) | 90 дней (ILM) |

### Composite checkpointer (ADR-010/ADR-011)

`RedisPostgresCheckpointer` (`orchestration/checkpointers/composite.py`): горячая запись в Redis DB 1 (WAL, `allkeys-lru`, 1 GB) + read-through восстановление из PostgreSQL при вытеснении. Выбор бэкенда: `CHECKPOINT_BACKEND=redis_postgres|redis_only|postgres_only`.

---

## 4. Фактическая структура `src/llm_client/`

> Дерево в §10 `ARCHITECT.md` описывает ранний проектный baseline; фактическая структура кода:

```
src/llm_client/
├── agent/            # graph.py, service.py, cycle_detection.py, router.py,
│   │                 # cost_guard.py, circuit_breaker.py, capability_matrix.py,
│   │                 # tool_calling_adapter.py, tools/, provider.py
├── api.py            # FastAPI: /sessions/{id}/cancel, /documents, SSE
├── config.py         # Pydantic settings, fail-fast валидация
├── mcp/              # server.py, sse_transport.py, tool_registry.py (MCP Server preview)
├── observability/    # access_log_ingestor.py, operational_writer.py,
│                     # forensic_writer.py, kms_provider.py, llm_metrics.py, idealidad.py
├── orchestration/    # checkpointers/: composite.py, redis_checkpointer.py,
│                     # postgres_checkpointer.py
├── rag/              # pipeline.py, retrieval/, rerankers/, semantic_cache.py, indexing/
├── security/         # pii_detector.py, pii_metadata.py
├── storage/          # s3.py, factory.py, base.py — только S3CompatibleStorage
├── transport/        # endpoint.py, publisher.py, subscriber.py, cancel.py, runtime_context.py
├── ui/               # app.py, chat.py, auto_cancel.py, client.py
└── types.py
```

Инфраструктура — `docker-compose.yml` (см. §2 выше), миграции — `migrations/`, конфиги — `ops/`. CI-workflows: `.github/workflows/` = `phase1-ci.yml`, `phase1-nightly.yml`, `phase2-ci.yml`, `phase2-nightly.yml`, `phase3-nightly.yml`, `checkpoint-nightly.yml`.

---

## 5. Применение правок в ARCHITECT.md

Полная in-place актуализация `analytics/ARCHITECT.md` (v1.4.0 → v1.5.0: шапка/changelog, §4.1 «Контейнеры» с портами, ASCII-схема §5, примечание к §10) подготовлена как коммит `bc375cc` «docs: актуализация схемы архитектуры в ARCHITECT.md по фактическому коду» (+84/−55 строк) и может быть применена по диффу из этого PR-обсуждения. Настоящий файл содержит полную фактическую схему и может использоваться как замена соответствующих секций.
