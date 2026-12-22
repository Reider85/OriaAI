# OriaAI — Corporate RAG, Evaluation, Hybrid Retrieval and Agent Scenarios

> Practical guide for running OriaAI as a search and question-answering layer over corporate documents, configuring retrieval quality, evaluating changes, and designing agent workflows.
>
> **Related documentation:** [Root README](../README.md) · [Full documentation](../docs/README.md) · [Every environment variable](../ENV.md) · [`.env.example`](../.env.example)

**Contents**

- [Scope and current status](#scope-and-current-status)
- [How the RAG pipeline works](#how-the-rag-pipeline-works)
- [Configuring OriaAI for corporate RAG](#configuring-oriaai-for-corporate-rag)
- [Preparing and loading a corporate corpus](#preparing-and-loading-a-corporate-corpus)
- [Searching the corpus through UI and API](#searching-the-corpus-through-ui-and-api)
- [Tuning retrieval and reranking](#tuning-retrieval-and-reranking)
- [Caches and cost control](#caches-and-cost-control)
- [Evaluation and A/B experiments](#evaluation-and-ab-experiments)
- [Hybrid and agent scenarios](#hybrid-and-agent-scenarios)
- [Operations, security and troubleshooting](#operations-security-and-troubleshooting)
- [Current limitations and extension points](#current-limitations-and-extension-points)

---

## Scope and current status

OriaAI is an environment-configured Python platform combining a FastAPI agent service, a Streamlit UI, a PostgreSQL-backed retrieval layer, optional vector search and rerankers, and Redis/PostgreSQL checkpointing. This guide describes what the code in this repository actually does today. Where a capability is a preview, an optional integration, or not implemented, it is marked explicitly.

| Capability | Current implementation | Notes |
|---|---|---|
| Document ingestion | `POST /documents` accepts JSON text (`content`), `user_id`, `source_type`, optional `source_uri` and `metadata` | There are no built-in SharePoint/Confluence/Jira/file-system connectors and no PDF/DOCX parser in the service. An external ETL/connector must extract and normalize text first. |
| Full-text retrieval | PostgreSQL `tsvector` + GIN index, queried with `websearch_to_tsquery` and ranked with `ts_rank` | Called the BM25 leg in the code and UI. No separate BM25 index is maintained. |
| Vector retrieval | Chroma or pgvector through LangChain, with OpenAI/custom/ZAI or local SentenceTransformer embeddings | `VECTOR_STORE_KIND=none` by default; hybrid retrieval then degrades to the BM25 leg. |
| Hybrid fusion | Weighted Reciprocal Rank Fusion (RRF) over vector and BM25 result lists | Weights must be strictly between 0 and 1 and sum to 1.0. |
| Reranking | BGE cross-encoder (local, default), Cohere API, identity, or a fallback chain | BGE model is downloaded separately unless already present. Cohere is optional and requires `COHERE_API_KEY`. |
| Index-time enrichment | Facts extraction into `documents_facts`; semantic answer cache in Redis DB 2 | Both are implemented as Phase 3 features; see [Caches and cost control](#caches-and-cost-control) for wiring details and limitations. |
| Evaluation | JSONL datasets plus deterministic A/B runners for reranker, hybrid retrieval, semantic cache, router shadow mode and ReAct pilot | The RAG evaluators use a synthetic corpus and `MockRetrievalPipeline`, not the live PostgreSQL/vector index. |
| Agent tools | `rag_query`, `web_search`, `file_export`; MCP server preview exposing the same tools | `file_export` produces real `md`/`txt` artifacts; slow formats are placeholders in the current phase. |
| Privileged APIs | `/admin/cost-guard/*` use the `ADMIN_TOKEN` header | There is no general authentication/RBAC middleware on `/documents` or `/sessions/*` in this codebase. Run the service behind a trusted network or gateway. |

**Configuration source of truth.** Runtime defaults come from the Pydantic `Settings` model in [`src/llm_client/config.py`](../src/llm_client/config.py), direct environment reads in RAG/UI/script modules, and Docker Compose overrides. Every variable is documented in [ENV.md](../ENV.md).

---

## How the RAG pipeline works

### End-to-end flow

```
 External connector / ETL
 (SharePoint, Confluence, file share, CRM, ...)
          |
          | normalized text + metadata -> POST /documents
          v
 +----------------------+      +-------------------------------+
 | PostgreSQL documents |      | Optional vector store          |
 | - content            |      | - Chroma or pgvector          |
 | - metadata JSONB     |      | - 1000-char chunks, 200        |
 | - generated tsvector |      |   overlap                      |
 | - SHA-256 hash       |      +---------------+---------------+
 +----------+-----------+                      |
            |                                  |
            +----------+-----------------------+
                       |
          query -> +---v-------------------+
                   | HybridRetriever       |
                   | vector + BM25 in      |
                   | parallel (or one leg) |
                   +---+-------------------+
                       |
                       v
             weighted RRF fusion (top 50)
                       |
                       v
          reranker chain (default BGE, top 5)
                       |
                       v
     chunks: source_uri, title, page, preview, score
                       |
                       v
               rag_query tool / agent
```

### Ingestion and indexing

`POST /documents` is handled by the agent service in [`src/llm_client/agent/service.py`](../src/llm_client/agent/service.py). The request is validated by `DocumentIngestRequest`:

| Field | Required | Meaning |
|---|---|---|
| `user_id` | yes | Collection/owner key. The database schema expects a UUID string and creates the matching `users` row during ingestion. |
| `content` | yes | Full text to index. Stored as one `documents` row and indexed by BM25. |
| `source_type` | no | Free-form source label, default `api`; also stored in vector chunk metadata. |
| `source_uri` | no | Canonical link or identifier of the source; returned with citations and stored in chunk metadata. |
| `metadata` | no | Arbitrary JSON object. `title` and `page` are read by retrieval/reranking output; `title` is also weighted in the generated `tsvector`. |

Indexing steps in [`src/llm_client/rag/indexing/hybrid_indexer.py`](../src/llm_client/rag/indexing/hybrid_indexer.py):

1. **BM25 / full-text leg.** The document is inserted into PostgreSQL (`documents` table). The `search_vector` column is `GENERATED ALWAYS AS STORED`; the current migration builds it from `content` (weight A) and `metadata->>'title'` (weight B). The unique `content_hash` (SHA-256 of `content`) makes insertion an upsert.
2. **Vector leg (optional).** When a vector store and embedding function are configured, text is split by the vector writer into ~1000-character chunks with ~200-character overlap and written to collection `documents`. Chunk metadata includes `document_id`, `user_id`, `chunk_index`, `source_uri` and `source_type`.
3. **Facts extraction (optional).** When enabled, an LLM extracts up to `FACTS_EXTRACTION_MAX_FACTS_PER_DOC` factual statements (document truncated to 5000 characters) and stores their embeddings in `documents_facts`. Failures are logged without failing ingestion.
4. The endpoint returns `{document_id, status, bm25_indexed, vector_indexed}`. `status` is `indexed` when no vector leg is configured and `partial` when a configured vector leg failed.

### Retrieval stages

The pipeline is implemented in [`src/llm_client/rag/pipeline.py`](../src/llm_client/rag/pipeline.py), with strategy settings in [`src/llm_client/rag/config.py`](../src/llm_client/rag/config.py).

1. **Vector leg.** `VECTOR_TOP_K` (default 20) candidates are fetched. `VECTOR_SEARCH_TYPE=mmr` (default) fetches `VECTOR_FETCH_K` (default 40) and diversifies with `VECTOR_LAMBDA_MULT` (default 0.5); `similarity` does a plain similarity search.
2. **BM25 leg.** PostgreSQL full-text query returns up to the retrieval limit, ordered by `ts_rank`. Optional fuzzy matching (`PG_FUZZY_MATCHING_ENABLED`) adds `pg_trgm` similarity when wired (see [current wiring notes](../ENV.md#current-wiring-notes)).
3. **Fusion.** In `hybrid` mode both legs run concurrently and are combined by weighted RRF:

   `score(d) = vector_weight / (60 + rank_vector(d)) + bm25_weight / (60 + rank_bm25(d))`

   `RAG_HYBRID_TOP_K` (default 50) limits the fused list. RRF uses ranks, not raw BM25/vector scores.
4. **Reranking.** When `RERANKER_ENABLED=true`, the fused list is reranked down to `RERANKER_TOP_K` (default 5) using BGE by default. If `RERANKER_FALLBACK_CHAIN` is set, named rerankers are tried in order. A reranker that fails its health check or raises is skipped; if all fail, the first `top_k` fused documents are returned unchanged with neutral score `1.0`.
5. **Output contract.** `RagPipeline.retrieve()` returns:

   ```json
   {
     "chunks": [
       {
         "source_uri": "confluence://SPACE/PAGE/123",
         "title": "On-call policy",
         "page": 2,
         "content_preview": "First 200 characters of the retrieved text...",
         "score": 0.83
       }
     ],
     "chunk_count": 1,
     "top_score": 0.83,
     "source_uris": ["confluence://SPACE/PAGE/123"]
   }
   ```

   Chunks carry a 200-character preview, not the full text. `score` means the reranker score after reranking, the RRF score when reranking is skipped/fused ranking is kept, or `1.0` for identity fallback, so scores are only comparable within the same configuration.

**Degradation behavior**

- `RAG_RETRIEVAL_STRATEGY=hybrid` with no vector store but a working PostgreSQL pool degrades to BM25-only.
- `hybrid` with neither a vector store nor PostgreSQL returns an empty result.
- `vector` with no vector store returns an empty result.
- `bm25` requires PostgreSQL; without it retrieval returns an empty result.
- Missing/empty query text returns an empty result rather than an error.

---

## Configuring OriaAI for corporate RAG

### Minimal setup sequence

```bash
cp .env.example .env
# edit .env (see profiles below; set at minimum LLM credentials)
docker compose up -d
curl http://127.0.0.1:8000/health
```

The compose agent service runs `alembic upgrade head` before starting, so the documents/facts schema (chain 004 -> 009) is applied automatically. To apply migrations manually on a host:

```bash
.\.venv\Scripts\python.exe -m alembic upgrade head
```

### Profile A — BM25-only, smallest footprint

Use this to validate ingestion and keyword search before adding embeddings.

```dotenv
LLM_PROVIDER=openai
OPENAI_API_KEY=sk-...
OPENAI_MODEL=gpt-4o-mini

RAG_RETRIEVAL_STRATEGY=hybrid
VECTOR_STORE_KIND=none
EMBEDDING_PROVIDER=none
RERANKER_ENABLED=false
FACTS_EXTRACTION_ENABLED=false
SEMANTIC_CACHE_ENABLED=false
TOOLS_ENABLED=rag_query,file_export
```

With `VECTOR_STORE_KIND=none`, hybrid retrieval runs BM25-only. `TOOLS_ENABLED` omits `web_search`, so `TAVILY_API_KEY` is not required. Disabling BGE reranking avoids the ~600 MB model download; enabling it improves ordering when the model is present.

### Profile B — Hybrid retrieval with Chroma

Best for a single-node local/staging deployment.

```dotenv
LLM_PROVIDER=openai
OPENAI_API_KEY=sk-...
OPENAI_MODEL=gpt-4o-mini

VECTOR_STORE_KIND=chroma
EMBEDDING_PROVIDER=openai
EMBEDDING_MODEL=text-embedding-3-small
CHROMA_PERSIST_DIR=./chroma_db

RAG_RETRIEVAL_STRATEGY=hybrid
RAG_BM25_WEIGHT=0.5
RAG_VECTOR_WEIGHT=0.5
RAG_HYBRID_TOP_K=50
RERANKER_ENABLED=true
RERANKER_NAME=bge
RERANKER_TOP_K=5
FACTS_EXTRACTION_ENABLED=false
SEMANTIC_CACHE_ENABLED=false
TOOLS_ENABLED=rag_query,file_export
```

Install the vector extra on the host (`pip install -e ".[dev,vector]"` or `pip install -e ".[vector]"`); inside Docker the service has its own environment and `/app/chroma_db` volume mount from `./chroma_db`.

### Profile C — Fully local embeddings plus hybrid retrieval

```dotenv
LLM_PROVIDER=openai
OPENAI_API_KEY=sk-...        # still required for OpenAI chat when this provider is selected

VECTOR_STORE_KIND=chroma
EMBEDDING_PROVIDER=local
LOCAL_EMBEDDING_MODEL=BAAI/bge-m3
LOCAL_EMBEDDING_MODEL_DIR=./models/bge-m3
LOCAL_EMBEDDING_DEVICE=cpu
LOCAL_EMBEDDING_BATCH_SIZE=32
CHROMA_PERSIST_DIR=./chroma_db
```

Download the local embedding model once:

```bash
.\.venv\Scripts\python.exe scripts\download_embedding_model.py
# roughly 2.2 GB
```

Cloud embedding providers (`openai`, `custom-openai`, `zai`) fall back to the local model when their credentials are missing. Use `EMBEDDING_PROVIDER=none` to disable embeddings explicitly. Note that semantic cache and facts extraction use OpenAI embeddings/LLM clients directly, so they are not suitable for an offline-only deployment without adjusting the code.

### Profile D — pgvector in PostgreSQL

```dotenv
VECTOR_STORE_KIND=pgvector
EMBEDDING_PROVIDER=openai
EMBEDDING_MODEL=text-embedding-3-small
DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5434/llm_client
```

The pgvector path uses the same database and collection name (`documents`). Its LangChain adapter (`langchain-postgres` or `langchain-community`) is optional and may need to be installed; if unavailable, the factory logs a warning and disables the store (hybrid then degrades to BM25). Keep embeddings and vector storage configured with the same provider and dimension over the lifetime of an index; changing models requires re-indexing.

### Profile E — Staging/production checklist

- Set `ENVIRONMENT=prod`; validation then requires `FORENSIC_STREAM_ENABLED=true` and `ADMIN_TOKEN`.
- Use `KMS_PROVIDER=vault` with a scoped `VAULT_TOKEN` instead of the dev root token.
- Configure a real S3-compatible endpoint and credentials; MinIO is mandatory in dev, replace with managed S3 in production.
- Use `PG_TEXT_SEARCH_CONFIG` matching the corpus language where supported, and review [database language notes](#full-text-language-and-scoping-notes).
- Set `TAVILY_API_KEY` if `web_search` remains in `TOOLS_ENABLED`; otherwise remove it from the tool list.
- Decide explicitly whether `SEMANTIC_CACHE_ENABLED` and `FACTS_EXTRACTION_ENABLED` should run, because they require OpenAI access in the current implementation.
- Put the agent service behind authentication/authorization and TLS; the ingestion and session endpoints do not ship with application auth.
- Run the evaluation and smoke checks in [Evaluation and A/B experiments](#evaluation-and-ab-experiments) against a representative corpus before switching traffic.

**Docker Compose note.** Compose overrides several variables for the `agent-service` container: `AGENT_SERVICE_PORT`, Redis URLs (in-network `redis:6379`), `DATABASE_URL` (`postgres:5432`), `S3_ENDPOINT=http://minio:9000`, `ENVIRONMENT=dev`, `FORENSIC_STREAM_ENABLED=false`, `KMS_PROVIDER=local`, `PII_DETECTOR_ENABLED=false`, model directories under `/app/models`, and `CHROMA_PERSIST_DIR=/app/chroma_db`. Editing those values in `.env` will not change the dev container behavior; host-side Streamlit/scripts still read `.env`. For production-like local testing, adjust `docker-compose.yml` or run the service outside Compose.

---

## Preparing and loading a corporate corpus

### 1. Build the connector/ETL outside OriaAI

OriaAI is the retrieval and agent layer, not a document-management connector. A typical ingestion service should:

1. Connect to each corporate source (for example SharePoint/OneDrive, Confluence, Jira, network file shares, CRM/ERP exports) using the organization's approved API or crawl method.
2. Extract plain text and normalize encoding. For PDFs/Office files, convert to text and preserve page/section metadata yourself.
3. Apply access-control and PII policy before sending content to the service. The configured Presidio PII detector is a detection/metadata component, not a redaction or access-control gateway.
4. Emit one logical document per retrievable unit with stable metadata:
   - `source_uri`: stable canonical URI or business key (used for citations and idempotent sync);
   - `metadata.title`: human-readable title (weighted by full-text search);
   - `metadata.page` (and any section/department/classification fields): preserved in the document JSONB and used in response formatting;
   - `source_type`: e.g. `confluence`, `sharepoint`, `pdf`, `jira`, `api`.
5. Keep a mapping from source URI/version to OriaAI `document_id` so updates and deletions target the right row.

Recommended text sizes: the generated `tsvector` indexes the full `content`; the optional vector leg splits around 1000 characters with 200-character overlap; facts extraction reads at most 5000 characters. Very large documents can be indexed as one row, but splitting by page/section often improves citations and reranking.

### 2. Choose the tenant/collection key

`user_id` is required on ingestion and is inserted into the `users` table. The schema column is UUID, so supply a UUID string (for example a stable UUID derived from your tenant/workspace key, not an arbitrary label). `RagPipeline.retrieve(..., user_id=...)` and `BM25Retriever` support scoping BM25 results when a non-empty, non-`anonymous` user ID is passed. **In the current agent path, `rag_query` and the `rag_retriever` node call the pipeline without forwarding the session `user_id`, so agent queries search across all documents.** Only direct callers that pass `user_id` get BM25 scoping today.

**Current tenancy caveat:** this is not full multi-tenant isolation. `content_hash` is globally unique, vector retrieval has no `user_id` metadata filter, the agent does not forward `user_id` into retrieval, and the API does not authenticate callers. Use one trusted collection per deployment or keep tenant-specific data in separate deployments/databases until RBAC and vector filtering are added.

### 3. Load documents asynchronously

`POST /documents` accepts JSON, not multipart file uploads. Example:

```bash
curl -sS -X POST http://127.0.0.1:8000/documents \
  -H "Content-Type: application/json" \
  -d '{
    "user_id": "8f14e45f-ea9f-4b2f-b6c6-0d5a3f6f2c11",
    "source_type": "confluence",
    "source_uri": "confluence://ENG/PAGE/12345",
    "metadata": {
      "title": "Incident response runbook",
      "page": 4,
      "department": "SRE",
      "updated_at": "2026-12-01T10:00:00Z"
    },
    "content": "Full normalized text of the page..."
  }'
```

Typical response:

```json
{
  "document_id": "0d0e4b1e-7d7e-4c55-8f1f-2d5a1d9e6b10",
  "status": "indexed",
  "bm25_indexed": true,
  "vector_indexed": false
}
```

- `vector_indexed` is `null` when no vector store is configured, `true` when chunks were written, and `false` when the configured vector leg failed. A failed vector leg returns `status: "partial"` while the BM25 row remains available.
- Writes are upserted by SHA-256 `content_hash`. Two identical texts submitted for different users collide on that global unique key; avoid posting duplicate content across tenants. The response's newly generated `document_id` is not a reliable lookup for a conflicting content hash; store IDs from your own source map or query the database.
- There is no bulk endpoint. For initial loads, use a bounded concurrent client with retries and rate limiting; keep requests below the service/DB timeout budgets.

### 4. Update and delete on source changes

Update content and metadata for an existing row:

```bash
curl -sS -X PUT http://127.0.0.1:8000/documents/0d0e4b1e-7d7e-4c55-8f1f-2d5a1d9e6b10 \
  -H "Content-Type: application/json" \
  -d '{
    "source_type": "confluence",
    "source_uri": "confluence://ENG/PAGE/12345",
    "metadata": {"title": "Incident response runbook", "page": 4},
    "content": "Updated normalized text..."
  }'
```

`PUT` updates the PostgreSQL content/hash/metadata (which regenerates `search_vector`), removes old facts, attempts best-effort vector cleanup/re-indexing, and returns `status: "updated"`. It does not change `user_id` or the document ID.

Delete a removed source document:

```bash
curl -sS -X DELETE http://127.0.0.1:8000/documents/0d0e4b1e-7d7e-4c55-8f1f-2d5a1d9e6b10
```

`DELETE` invalidates semantic-cache entries that reference the document, deletes the PostgreSQL row (cascading facts), and returns `{"status":"deleted","document_id":"..."}`. In the current implementation, vector-store cleanup on delete is only a best-effort/placeholder log rather than a guaranteed chunk deletion. If you use Chroma or pgvector, reconcile stale vector chunks after deletes or rebuild the collection during sync jobs.

### 5. Verify the index

```bash
# Health
curl http://127.0.0.1:8000/health

# PostgreSQL row and generated tsvector presence
docker compose exec postgres psql -U postgres -d llm_client -c \
  "SELECT id, user_id, source_type, source_uri, metadata->>'title' AS title,
          length(content) AS chars, search_vector IS NOT NULL AS has_vector
   FROM documents ORDER BY created_at DESC LIMIT 10;"

# Facts count when extraction is enabled
docker compose exec postgres psql -U postgres -d llm_client -c \
  "SELECT document_id, count(*) FROM documents_facts GROUP BY document_id LIMIT 10;"
```

Then run a test query through the UI or API and inspect the returned `source_uris`, `title`, `page`, `content_preview` and scores.

### Full-text language and scoping notes

- The generated `search_vector` expression in migrations 007/008 is hardcoded to the PostgreSQL `english` configuration, while the query side exposes `PG_TEXT_SEARCH_CONFIG`. For Russian or another language, create a matching generated column/index migration and ensure the retriever uses the same configuration; changing only the environment variable is not sufficient in the current revision.
- At the `RagPipeline`/`BM25Retriever` level, BM25 scopes by `user_id` only when a non-empty, non-`anonymous` value is passed; passing no user identifier searches across all documents. The current agent tool/node does not forward the session `user_id`, so agent retrieval is global. Vector search has no metadata filter, so a vector-enabled deployment should be treated as single-collection unless you add forwarding and filtering.
- `metadata.title` affects full-text ranking (weight B) and is returned in citations when present; `source_uri` is the fallback title.

---

## Searching the corpus through UI and API

### Streamlit UI

Open `http://localhost:8501` (or the port supplied to `scripts/start.ps1`). In the sidebar Settings panel:

- enable **RAG query (documents)** (and optionally web search/file export);
- choose **Strategy**: `hybrid` (BM25 + vector), `vector`, or `bm25`;
- choose **top_k** (1-20; default 5 in the UI);
- choose **Reranker**: `bge`, `cohere`, or `none`;
- optionally choose the router policy and tool-calling mode.

The UI sends these as per-request `settings` to the agent service; they override environment defaults for that request. Keep `rag_query` enabled and ask a question referencing your corpus ("Find the incident response policy for Sev-1 outages and cite the page"). Tool-call previews and RAG citations show retrieved sources.

### HTTP API

The agent service is at `http://127.0.0.1:8000` by default.

| Method and path | Purpose |
|---|---|
| `GET /health` | Liveness/readiness |
| `POST /sessions/{session_id}/chat` | Start an agent run; body `{message, user_id?, settings?}`; returns `202` |
| `GET /sessions/{session_id}/stream` | SSE stream of tokens, tool events, retrieved documents, errors and completion |
| `POST /sessions/{session_id}/cancel` | Cancel a running session (Redis DB 0 pub/sub) |
| `DELETE /sessions/{session_id}/context` | Delete the session checkpoint/context |
| `POST /documents` | Ingest a document |
| `PUT /documents/{document_id}` | Update/re-index a document |
| `DELETE /documents/{document_id}` | Delete a document |
| `GET /artifacts/{artifact_id}` | Download an exported artifact |
| `GET /metrics` | Prometheus metrics |
| `POST /admin/cost-guard/reset`, `GET /admin/cost-guard/status` | Admin budget controls; require `admin_token` header |
| `/mcp/tools`, `/mcp/tools/{name}`, `/mcp/health` | MCP server preview when `MCP_SERVER_ENABLED=true` |

Example RAG chat request:

```bash
curl -sS -X POST http://127.0.0.1:8000/sessions/demo-session/chat \
  -H "Content-Type: application/json" \
  -d '{
    "message": "Find the incident response runbook and summarize escalation steps.",
    "user_id": "8f14e45f-ea9f-4b2f-b6c6-0d5a3f6f2c11",
    "settings": {
      "tools_enabled": ["rag_query"],
      "retrieval_strategy": "hybrid",
      "reranker": "bge",
      "top_k": 5
    }
  }'

curl -N http://127.0.0.1:8000/sessions/demo-session/stream
```

The SSE stream is the output channel; the POST returns immediately with `{"status":"ok","session_id":"demo-session"}`. A session ID is application-generated or caller-selected; reuse a stable ID for multi-turn conversation and reset with the context endpoint when you want a clean thread.

### How the agent decides to retrieve

- Tools are selected from `TOOLS_ENABLED` at startup, and a request can override the subset with `settings.tools_enabled` (an explicit empty list disables tools for that request).
- With tools bound, the planner LLM may call `rag_query` with a query argument and optional `top_k` (validated 1-20). The tool returns the chunks contract above.
- Independently, the graph has a lightweight `rag_first` heuristic: if the latest human message contains one of `найди`, `search`, `find`, `документ`, `look up`, `поиск`, and no `rag_query` tool call has already retrieved that same normalized query, it routes through a `rag_retriever` node. This is a keyword heuristic, not semantic intent classification; use a model with reliable tool calling for production flows and do not depend on trigger words alone.
- In a multi-turn run, the graph loops between planner and tool executor until a direct answer is produced, `max_iterations` (10) is reached, cycle detection fires, or cancellation/timeout occurs.

---

## Tuning retrieval and reranking

### Retrieval parameters

| Variable | Default | Effect | Practical guidance |
|---|---|---|---|
| `RAG_RETRIEVAL_STRATEGY` | `hybrid` | Selects `vector`, `bm25`, or `hybrid` | Start with `hybrid` when a vector store is healthy; use `bm25` for SKUs, error codes, contract clauses, exact names; use `vector` only for semantic exploration. |
| `RAG_BM25_WEIGHT` / `RAG_VECTOR_WEIGHT` | `0.5` / `0.5` | RRF weights in hybrid mode | Must both be > 0, < 1, and sum to 1.0 (strict validation). Raise BM25 weight for exact identifiers; raise vector weight for paraphrased questions. |
| `RAG_HYBRID_TOP_K` | `50` | Candidates kept after fusion before reranking | Keep well above `RERANKER_TOP_K` so the reranker has choices. |
| `VECTOR_TOP_K` | `20` | Vector candidates (and current default per-leg count in hybrid) | 10-50 is typical; larger values increase latency and context work. |
| `VECTOR_FETCH_K` | `40` | MMR candidate pool | Must exceed `VECTOR_TOP_K` for MMR to have room to diversify. |
| `VECTOR_SEARCH_TYPE` | `mmr` | `mmr` or `similarity` | MMR reduces near-duplicate chunks; similarity is simpler/faster. Any value other than `mmr` is treated as similarity. |
| `VECTOR_LAMBDA_MULT` | `0.5` | MMR relevance/diversity trade-off | Higher favors relevance; lower favors diversity. |
| `VECTOR_SCORE_THRESHOLD` | `0.0` | Declared minimum score threshold | Currently not applied by the retriever factory in this revision; rely on reranking/top-k thresholds instead. |
| `BM25_TOP_K` | `20` | Per-leg candidate count for BM25 | Current `HybridRetriever` defaults both legs to `VECTOR_TOP_K` when no explicit per-leg value is passed; verify wiring before relying on a different BM25 value. |
| `RERANKER_TOP_K` | `5` | Final chunks returned to the agent | 3-8 is typical for context cost; UI `top_k` overrides per request. |
| `PG_TEXT_SEARCH_CONFIG` | `english` | Query-side PostgreSQL text search config | See language caveat above; generated tsvector remains English in current migrations. |
| `PG_FUZZY_MATCHING_ENABLED` | `false` | Enables `pg_trgm` fuzzy matching | Settings exists; current retriever construction defaults fuzzy off, so wire it explicitly before relying on it. |

### Reranker parameters

| Variable | Default | Effect |
|---|---|---|
| `RERANKER_ENABLED` | `true` | Disables reranking when false; still truncates to `RERANKER_TOP_K`. |
| `RERANKER_NAME` | `bge` | Reranker used by `RagPipeline`: `bge`, `cohere`, `identity` (plus registered names). If `cohere` is selected without `COHERE_API_KEY`, config falls back to `bge`. |
| `RERANKER_FALLBACK_CHAIN` | empty | Comma-separated ordered chain (max 3), e.g. `cohere,bge,identity`. When empty, the single `RERANKER_NAME` reranker is used. |
| `RERANKER_DEFAULT` | `bge` in `.env.example`; code fallback `identity` | Default for registry consumers (`get_default_reranker`); the pipeline itself reads `RERANKER_NAME`. |
| `RERANKER_MODEL_NAME` | `BAAI/bge-reranker-base` | HuggingFace model ID for BGE (278M parameters, roughly 600 MB on disk). |
| `RERANKER_MODEL_DIR` | `./models/bge-reranker-base` | Local model directory; if it exists, BGE loads from it, otherwise from the model ID (downloading if allowed). Compose uses `/app/models/bge-reranker-base`. |
| `RERANKER_DEVICE` | `cpu` | `cpu` or `cuda`. |
| `RERANKER_MAX_LENGTH` | `512` | Max sequence length passed to the cross-encoder and used to truncate document text. |
| `RERANKER_BATCH_SIZE` | `8` | Cross-encoder batch size (increase for GPU). |
| `COHERE_API_KEY` | empty | Required for Cohere reranker; absence triggers fallback to BGE. |
| `COHERE_RERANK_MODEL` | `rerank-multilingual-v3.0` | Cohere rerank model. |
| `COHERE_TIMEOUT_SECONDS` | `10` | Cohere timeout; values are parsed as integer seconds. |
| `COHERE_MONTHLY_BUDGET` | `50` | Documented budget placeholder; not enforced by the Cohere adapter in this revision. |

Download BGE once (the start script does this if missing and reranking is enabled):

```bash
.\.venv\Scripts\python.exe scripts\download_bge_reranker.py
```

Reranking trade-offs: BGE runs locally on CPU/GPU and adds model inference time; Cohere adds network latency and per-call cost but avoids local model memory. Identity/disabled reranking returns fusion order and is useful as an A/B baseline.

### Choosing a configuration

| Need | Suggested starting point |
|---|---|
| Fast keyword lookup over policies/contracts | `RAG_RETRIEVAL_STRATEGY=hybrid`, BM25 weight 0.6-0.7, BGE rerank, `RERANKER_TOP_K=5`, `RERANKER_ENABLED=true` |
| Semantic questions over documentation | hybrid 0.4-0.5 BM25 weight, vector store + embeddings, reranker enabled |
| SKU/error-code/ticket-ID lookup | BM25-only or hybrid with high BM25 weight; optionally enable `PG_FUZZY_MATCHING_ENABLED` after wiring |
| Lowest latency / no model download | `RERANKER_ENABLED=false`, Chroma+tiny/fast embedding or BM25-only; watch recall in A/B test |
| Strict source freshness | disable semantic cache or keep TTL small; run updates/deletes promptly; reconcile vector chunks |

---

## Caches and cost control

### Semantic answer cache (Redis DB 2)

Controlled by `SEMANTIC_CACHE_ENABLED`, `REDIS_SEMANTIC_CACHE_URL` (must not use DB 0 pub/sub or DB 1 checkpoint WAL), `SEMANTIC_CACHE_TTL_SECONDS` (default 86400), `SEMANTIC_CACHE_SIMILARITY_THRESHOLD` (default 0.92), `SEMANTIC_CACHE_MAX_ENTRIES` (default 10000), `SEMANTIC_CACHE_INVALIDATION_TIMEOUT_SECONDS` (default 60).

- Cache entries are query embeddings plus an answer and referenced document IDs; a cosine similarity at or above the threshold is a hit. Answers without referenced document IDs are not cached, because ungrounded model answers can change with context.
- Current implementation uses `OpenAIEmbeddings` with `FACTS_EMBEDDING_MODEL` when constructing the cache, so `OPENAI_API_KEY` must be available when the cache is enabled, even if another chat provider is configured. The cache also needs document identifiers in retrieved chunks; RAG output currently exposes `source_uri` and previews, so verify hit behavior with `scripts/probe_semantic_cache.py` before relying on it in production.
- `SEMANTIC_CACHE_MAX_ENTRIES` is a soft cap; eviction currently relies on Redis `allkeys-lru` rather than an active sorted-set trim. `SEMANTIC_CACHE_INVALIDATION_TIMEOUT_SECONDS` is the target budget; update/delete paths invoke invalidation synchronously before mutation, but the timeout field is not itself enforced by a separate timer.
- Semantic cache is a cost optimization, not a source of truth. Prefer disabling it while validating corpus freshness or when answers must always include fresh citations.

Useful check:

```bash
.\.venv\Scripts\python.exe scripts\probe_semantic_cache.py
```

### Facts extraction (Tier-1, PostgreSQL)

Controlled by `FACTS_EXTRACTION_ENABLED`, `FACTS_EXTRACTOR_MODEL` (`gpt-4o-mini`, `gpt-4o`, or `gpt-3.5-turbo`), `FACTS_EXTRACTION_MAX_FACTS_PER_DOC` (default 10), `FACTS_EMBEDDING_MODEL` (`text-embedding-3-small` or `text-embedding-3-large`), and `FACTS_EMBEDDING_DIMENSION` (1536 or 3072).

- Facts are extracted at index time with an OpenAI chat model and OpenAI embeddings, stored in `documents_facts`, and indexed with an HNSW vector index and a full-text index. Failures are non-fatal for ingestion.
- `FACTS_EXTRACTION_ENABLED` does not alter the default `RagPipeline` retrieval flow in this revision: the pipeline fuses BM25 and the configured vector store and does not automatically query `documents_facts` when building the final context. Treat facts as an enrichment dataset ready for a future retrieval stage or custom tool unless you add that integration.
- If you do not have OpenAI credentials or want to minimize indexing cost/latency, set `FACTS_EXTRACTION_ENABLED=false` and set `SEMANTIC_CACHE_ENABLED=false`.

### Cost-aware LLM router

The router is optional (`LLM_ROUTER_ENABLED=false` by default) and can send traffic to models by policy. Useful settings: `LLM_ROUTER_DEFAULT_POLICY` (`cost_priority`, `latency_priority`, `quality_priority`, `privacy_priority`), `LLM_ROUTER_TRAFFIC_PERCENT` (0-100 rollout percentage), `LLM_ROUTER_SHADOW_MODE` (log decisions without applying), `LLM_MONTHLY_BUDGET_USD`, `LLM_ROUTER_COST_GUARD_THRESHOLD` (ratio 0< x <=1; at 80% spend traffic switches to the cheapest model), `LLM_CIRCUIT_BREAKER_ERROR_THRESHOLD` (0< x <=1), and `LLM_ROUTER_TRAFFIC_SPLIT` (JSON map of provider:model to probabilities).

- Roll out safely: enable the router with `LLM_ROUTER_ENABLED=true`, set `LLM_ROUTER_TRAFFIC_PERCENT` small, keep `LLM_ROUTER_SHADOW_MODE=true` to compare decisions, and inspect logs/metrics before increasing traffic.
- `LLM_ROUTER_TRAFFIC_PERCENT=100` routes all traffic through the router; percentages between 1 and 99 are sampled per request.
- The admin budget endpoints use `ADMIN_TOKEN` in the `admin_token` request header and return 403 when missing/mismatched. Always set a strong token in production.

---

## Evaluation and A/B experiments

### What is measured

`RAGEvaluator` in [`src/llm_client/rag/eval/evaluator.py`](../src/llm_client/rag/eval/evaluator.py) evaluates a JSONL dataset of queries with known relevant document IDs:

- **Recall@5** — a query is a hit if any of the top-5 retrieved IDs is in `relevant_doc_ids`; the reported metric is the fraction of hit queries. It is binary per query, not fractional recall across all relevant IDs.
- **Per-category recall@5 and average latency** — grouped by the dataset's `category` field (for example `exact_term`, `semantic`).
- **A/B criteria** in `RAGEvaluator.ab_test()`: overall recall@5 improvement >= threshold (default 15%), semantic-category improvement >= threshold (default 15%), and treatment-minus-baseline latency overhead < threshold (default 100 ms). The hybrid script intentionally applies a regression gate instead: 0% minimum improvement and a 10,000 ms latency budget.

**Important limitation:** the repository's A/B runners use a deterministic synthetic corpus (100 short documents) and `MockRetrievalPipeline` to compare retrieval strategies and rerankers. They validate the evaluation harness and relative behavior, but they do not issue queries against your live `documents` table or your ingested corporate corpus. Results are not a substitute for a live-corpus evaluation.

### Dataset format

Datasets live under [`datasets/rag_eval/`](../datasets/rag_eval). One JSON object per line:

```json
{"query": "Redis connection configuration", "relevant_doc_ids": ["doc_1"], "category": "exact_term", "subtype": "error_code"}
{"query": "How do I configure a connection pool", "relevant_doc_ids": ["doc_4", "doc_15"], "category": "semantic"}
```

Required fields: `query` (non-empty string), `relevant_doc_ids` (non-empty list of non-empty strings), `category` (non-empty string). Optional fields such as `subtype` are used by scripts for breakdowns. Dataset loading/reporting is in [`evaluator.py`](../src/llm_client/rag/eval/evaluator.py); the reference corpus is in [`corpus.py`](../src/llm_client/rag/eval/corpus.py) and [`mock_pipeline.py`](../src/llm_client/rag/eval/mock_pipeline.py).

### Running the existing evaluations

```bash
# Reranker vs no reranker (synthetic corpus; writes reports/ab_test_reranker_*.json)
.\.venv\Scripts\python.exe scripts\ab_test_reranker.py --queries 20 --output reports

# Hybrid vs vector-only exact-term recall (synthetic corpus)
.\.venv\Scripts\python.exe scripts\ab_test_hybrid_rag.py --queries 15 --output reports
.\.venv\Scripts\python.exe scripts\ab_test_hybrid_rag.py --quick --output reports

# Semantic-cache pilot metrics (requires Redis DB 2 and cache embeddings)
.\.venv\Scripts\python.exe scripts\ab_test_semantic_cache.py \
  --queries-file datasets/rag_eval/phase3_semantic_cache_eval.jsonl

# Router shadow-mode pilot (default 60 minutes; use --offline for a short smoke run)
.\.venv\Scripts\python.exe scripts\ab_test_router_shadow_mode.py \
  --offline --duration-minutes 0 --max-requests 5 --interval-seconds 0

# ReAct tool-calling pilot (requires a reachable Ollama endpoint/model)
.\.venv\Scripts\python.exe scripts\pilot_ollama_react.py \
  --ollama-url http://localhost:11434 --model llama3.1:8b --variant v2_tolerant
```

Reports are JSON files under `reports/` unless a different `--output` is supplied. The semantic-cache script prints its report and may exit before writing `--output`; capture stdout or inspect its exit code (`0` pass, `2` partial, `1` rollback required) in automation. The router shadow script emits `router_shadow_comparison` operational events and checks cost predictability (stdev <= 0.10), overrun rate <= 20%, and that decisions are logged.

Pilot thresholds are configurable: `PILOT_SEMANTIC_CACHE_HIT_RATE_THRESHOLD` (0.15), `PILOT_SEMANTIC_CACHE_STALE_RATE_THRESHOLD` (0.01), `PILOT_SEMANTIC_CACHE_HIT_LATENCY_MS` (100), `PILOT_SEMANTIC_CACHE_ROLLBACK_HIT_RATE` (0.10), `PILOT_SEMANTIC_CACHE_AVG_LLM_COST_USD` (0.001).

### Evaluating a real corporate corpus

To measure actual retrieval quality you need to add a live-corpus harness. A practical procedure:

1. **Build a golden set.** Sample 50-200 real questions and map each to the actual `documents.id` IDs (or source URIs) that answer it. Include a balanced set of exact identifiers/SKUs/error codes, policy/process questions, multi-document questions, and unanswerable questions. Keep a held-out split if you will tune weights.
2. **Export or query the live index.** Add an adapter around `RagPipeline`/`HybridRetriever` that runs the same strategy/reranker configuration as production and returns `id`/`source_uri` for each chunk. The current `RAGEvaluator` constructs `MockRetrievalPipeline` internally, so this requires a small code extension or a separate evaluation script; do not assume the mock numbers reflect production.
3. **Run baselines and treatments.** Compare at least: BM25-only, vector-only (if enabled), hybrid, hybrid + reranker, and weight variants. Record latency alongside recall, because reranking and vector calls add cost.
4. **Check the reranker and cache criteria before rollout.** Require recall improvement without unacceptable latency regression; a reranker that improves synthetic recall but exceeds the latency budget should stay disabled or be limited to high-value requests.
5. **Re-run after corpus/schema changes.** Document updates, embedding-model changes, new connectors, and `PG_TEXT_SEARCH_CONFIG` changes can invalidate comparisons.

`datasets/rag_eval/phase3_semantic_cache_eval.jsonl` is the cache pilot dataset. Its expected semantic duplicates are useful as a template for cache hit testing, but it is not a substitute for your own duplicate-question set.

---

## Hybrid and agent scenarios

### Shared agent mechanics

- **Tools:** `rag_query` (corporate retrieval), `web_search` (Tavily; requires `TAVILY_API_KEY`), and `file_export` (writes markdown/text to S3/MinIO, slow formats are placeholders). The default tool set is all three; control it with `TOOLS_ENABLED` and per-request `settings.tools_enabled`.
- **Tool calling modes:** `native` (provider function calling), `react` (prompt-emulated tool calling for models without native support), and `hybrid` (native with ReAct fallback when parsing fails). The `ToolCallingAdapter` chooses by provider/model capability matrix unless `settings.tool_calling_mode` is supplied; `REACT_PROMPT_VARIANT` selects `v1_strict`, `v2_tolerant`, or `v3_cot`.
- **Cancellation:** each chat registers a token and subscribes to Redis DB 0; `POST /sessions/{id}/cancel` or the UI Stop button publishes a cancel event. The graph checks cancellation before each node and cancels in-flight LLM/tool calls; partial answers are emitted/persisted where available. Closing the browser tab sends a best-effort beacon cancel.
- **Runaway protection:** state-delta cycle detection (`CYCLE_DETECTION_ENABLED`, threshold `CYCLE_DETECTION_THRESHOLD` default 0.95), `max_iterations` (10 in the chat service), and hard LLM/tool invoke timeouts (`LLM_INVOKE_TIMEOUT_SECONDS`; see wiring note in [ENV.md](../ENV.md#current-wiring-notes)).
- **Durability:** sessions are checkpointed with the selected `CHECKPOINT_BACKEND` (`redis_postgres` default composite; Redis DB 1 WAL + PostgreSQL snapshot, with recovery on restart). `DELETE /sessions/{id}/context` clears a thread. Clearing context is the right action when starting a new topic in the same session ID.
- **Privacy/audit:** PII detection scores user messages and stores only entity types/spans in metadata (`PII_METADATA_ENABLED`); operational logs are masked, and the encrypted forensic stream is enabled by `FORENSIC_STREAM_ENABLED` (with Vault transit in production). Compose dev overrides PII detector to off and KMS to local for fast local startup.

### Scenario 1 — Grounded policy Q&A with citations

**User goal:** "What does our incident response runbook say about Sev-1 escalation?"  
**Flow:** planner calls `rag_query` (or the `rag_first` trigger path) with a query and `top_k=5`; hybrid retrieval fuses BM25 + vector, reranks with BGE; response cites `title`/`source_uri` and pages.  
**Configuration:** Profile B/C; `TOOLS_ENABLED=rag_query`; `RERANKER_ENABLED=true`; `RERANKER_TOP_K=5`; load the runbook with `metadata.title` and `metadata.page`.  
**What to inspect:** SSE retrieved-docs event, tool-call preview (`chunk_count`, `top_score`), citations in the UI, low scores on out-of-corpus questions.  
**Limitations:** chunks expose 200-character previews to the tool response; for long policy answers ensure the source text is chunked/metadata-rich or add a full-content tool/context stage.

### Scenario 2 — Exact identifier lookup (SKU, error code, ticket, clause)

**User goal:** "What changed for SKU AX-4410-B since Q3?" or "Find error E-1042 in the gateway logs docs."  
**Flow:** lexical match is critical; run BM25-only or hybrid with higher `RAG_BM25_WEIGHT` (e.g. 0.65), optionally fuzzy matching after wiring. Reranker can still help order exact hits.  
**Configuration:** `RAG_RETRIEVAL_STRATEGY=bm25` or hybrid with weights 0.65/0.35; `RERANKER_NAME=bge`; consider `TOOLS_ENABLED=rag_query` to avoid web results diluting the answer.  
**What to inspect:** `source_uri` and `title` for exact hit presence; compare recall on an `exact_term` golden set.  
**Limitations:** generated `tsvector` is English unless you add language-specific migrations; `PG_FUZZY_MATCHING_ENABLED` is not wired into the current retriever factory.

### Scenario 3 — Combined internal + external research

**User goal:** "Summarize our internal security policy and compare it with the latest public NIST guidance."  
**Flow:** enable both `rag_query` and `web_search`; the planner chooses tools, may call them in sequence, and combines tool messages in a final answer. `rag_query` stays private to your corpus; `web_search` calls Tavily.  
**Configuration:** `TOOLS_ENABLED=web_search,rag_query` (and optionally `file_export`); `TAVILY_API_KEY`; `TAVILY_SEARCH_DEPTH=basic` for speed or `advanced` for depth; set `TAVILY_TIMEOUT_SECONDS` and `TAVILY_SNIPPET_MAX_CHARS` to bound cost/context.  
**What to inspect:** SSE tool-call events for each tool, snippet counts, and citations; verify `TAVILY_API_KEY` is present or startup validation rejects the tools list.  
**Limitations:** web results are public third-party content; apply your own data-loss policy before sending sensitive prompts to any external LLM or search provider.

### Scenario 4 — Multi-turn investigation with context reset

**User goal:** Ask follow-ups over several messages about a contract, then start a different contract in the same UI session.  
**Flow:** use a stable session ID; the LangGraph checkpointer stores conversation state so follow-ups preserve context. When switching topics, call `DELETE /sessions/{session_id}/context` (or the UI Clear context action), which deletes the checkpoint thread and clears the in-memory session.  
**Configuration:** checkpointer backend and TTL (`CHECKPOINT_BACKEND`, `REDIS_CHECKPOINT_TTL_SECONDS`); `CYCLE_DETECTION_ENABLED=true`; moderate `max_iterations` via service defaults.  
**What to inspect:** checkpoint persistence across service restart (composite recovery), no stale context after reset, and cache invalidation after document updates.

### Scenario 5 — Long-running analysis with user cancellation

**User goal:** A multi-step tool/LLM run takes too long; the user presses Stop or closes the tab.  
**Flow:** UI calls `POST /sessions/{id}/cancel` (or sends a `sendBeacon` on unload) → Redis DB 0 publish → subscriber sets the token → graph raises `GraphCancelled` before/within the next node and emits a cancelled SSE event with partial answer if present.  
**Configuration:** Redis reachable on `REDIS_URL`; `REDIS_URL` is DB 0 only (do not mix with DB 1/2); optional LLM timeout `LLM_INVOKE_TIMEOUT_SECONDS`.  
**What to inspect:** cancellation logged in operational and forensic streams, session state cleanup, and partial answer handling in the UI.

### Scenario 6 — Prevent runaway loops and duplicated retrieval

**User goal:** Ensure agents do not loop forever or re-run identical `rag_query` retrieval calls.  
**Flow:** `IterationMonitor` compares consecutive state deltas; similarity above `CYCLE_DETECTION_THRESHOLD` flags `cycle_detected`; the graph also enforces `max_iterations=10`. The route guard skips the heuristic `rag_retriever` if a `rag_query` tool call already returned chunks for the same normalized query.  
**Configuration:** `CYCLE_DETECTION_ENABLED=true`, `CYCLE_DETECTION_THRESHOLD=0.95` (lower flags loops earlier, higher tolerates more variation); keep `RAG` tools in the request subset unless intentionally disabling retrieval.  
**What to inspect:** cycle-detected logs/SSE events and token usage per session.

### Scenario 7 — Export analysis as an artifact

**User goal:** "Write the comparison as a markdown report I can download."  
**Flow:** enable `file_export`; the model calls the tool with content and format; `md`/`txt` writes an artifact to S3/MinIO and returns `artifact_id`, URL path `/artifacts/{artifact_id}`; the UI renders a download button.  
**Configuration:** `TOOLS_ENABLED` includes `file_export`; S3/MinIO reachable (`S3_*`, bucket lifecycle rules); artifact download uses `S3_BUCKET`.  
**Limitations:** `pdf`, `docx`, `odt`, `xls`, `xlsx` are placeholder slow paths in this revision (they return a generating status and a `.txt` placeholder artifact); only `md`/`txt` are production-ready exports. Artifact retention follows the bucket lifecycle (30 days in the dev setup).

### Scenario 8 — Local/private model with ReAct tool calling

**User goal:** Run with a model that lacks native function calling (for example an Ollama model) while still allowing tools.  
**Flow:** `LLM_PROVIDER=ollama` is validated as an allowed value, but `LLMProviderFactory` currently raises `NotImplementedError` for Ollama in Phase 1/2 and the service falls back to a placeholder response in the simple path; the repository's supported route for local models is the `scripts/pilot_ollama_react.py` pilot and the `ToolCallingAdapter` in `react`/`hybrid` mode.  
**Configuration:** install `llm-client[ollama]`, run Ollama, choose `tool_calling_mode="react"` in request settings and a `REACT_PROMPT_VARIANT` (`v1_strict`, `v2_tolerant`, `v3_cot`). For native-capable providers use `native` or `hybrid` (native first, ReAct fallback on parse failure).  
**What to inspect:** ReAct parse failures, tool execution success rate (pilot target >= 80%), and latency.  
**Limitations:** full Ollama provider integration is a roadmap item; do not set `LLM_PROVIDER=ollama` in a production Compose deployment expecting real completions in this revision.

### Scenario 9 — Cost-aware routing and budget guard

**User goal:** Keep monthly LLM spend under control while preserving quality for high-value requests.  
**Flow:** with `LLM_ROUTER_ENABLED=true` and rollout percent > 0, `LLMRouter` picks provider/model from policy, cost table, capability matrix, budget guard and circuit breaker; shadow mode logs what it would choose without changing the actual provider.  
**Configuration:** `LLM_MONTHLY_BUDGET_USD`, `LLM_ROUTER_DEFAULT_POLICY`, `LLM_ROUTER_TRAFFIC_SPLIT`, `LLM_ROUTER_TRAFFIC_PERCENT`, `LLM_ROUTER_COST_GUARD_THRESHOLD`, `LLM_CIRCUIT_BREAKER_ERROR_THRESHOLD`, `LLM_ROUTER_SHADOW_MODE`, optional `MODEL_COSTS_CONFIG_PATH` / `MODEL_CAPABILITIES_CONFIG_PATH` YAML overrides. Use `GET /admin/cost-guard/status` with `admin_token` to inspect spend; `POST /admin/cost-guard/reset` resets it.  
**What to inspect:** `router_shadow_comparison` operational events, `llm_client_*` cost/budget metrics, circuit-breaker state, and provider error rates.  
**Limitations:** custom cost/capability YAML files are only loaded if the path exists; missing paths fall back to built-in defaults. `CUSTOM-OPENAI`/`ZAI` capability entries should be kept aligned with the model names you route to.

### Scenario 10 — External agents via MCP preview

**User goal:** Let another agent call OriaAI's retrieval/export tools over the Model Context Protocol.  
**Flow:** set `MCP_SERVER_ENABLED=true` (`MCP_SERVER_TRANSPORT=sse` supported; `websocket` is validated but not a full production transport yet). The service mounts `/mcp/tools`, `/mcp/tools/{name}`, and `/mcp/health`, exposing `rag_query`, `file_export`, `web_search`.  
**Configuration:** `MCP_SERVER_ENABLED=true`, allowed transport, tool credentials, and trusted network placement. The UI MCP checkbox is display-only; the actual toggle is the env variable.  
**Limitations:** preview feature; no OAuth/signed manifests in this revision; do not expose it publicly without a gateway and authentication.

---

## Operations, security and troubleshooting

### Health, ports and logs

| Service | Default endpoint | Notes |
|---|---|---|
| Agent service | `http://127.0.0.1:8000` (`/health`, `/metrics`) | Host port `AGENT_SERVICE_HOST_PORT`; container port `AGENT_SERVICE_PORT` |
| Streamlit UI | `http://127.0.0.1:8501` | `APP_PORT`/start-script `-Port`; UI logs under `scripts/.runtime/` |
| PostgreSQL 16 + pgvector | `localhost:5434` | In-container `postgres:5432`; database `llm_client` |
| Redis 7 | `localhost:6380` | DB 0 pub/sub, DB 1 checkpoint WAL, DB 2 semantic cache; in-container `redis:6379` |
| MinIO | API `localhost:9000`, console `localhost:9001` | Buckets `llm-client-files` (30-day lifecycle), `llm-client-forensic` (90-day lifecycle) |
| Vault | `http://localhost:8200` | Dev token `root`; transit key for forensic encryption |
| Prometheus / Grafana / ideality exporter | `localhost:9090` / `3000` / `9101` | Ports configurable |

Useful diagnostics:

```bash
# Agent logs
docker compose logs -f agent-service

# Prometheus metrics exposed by the service
curl -s http://127.0.0.1:8000/metrics | findstr /C:"llm_client_reranker" /C:"llm_client_rag" /C:"llm_client_checkpoint"

# Infrastructure status
docker compose ps
curl http://127.0.0.1:8000/health
docker compose exec redis redis-cli ping
docker compose exec postgres psql -U postgres -d llm_client -c "\dt"
```

Metrics relevant to RAG: `llm_client_reranker_latency_ms`, `llm_client_reranker_input_count`, `llm_client_reranker_output_count`, `llm_client_reranker_error_count`, `llm_client_reranker_fallback_count` (labels `primary`, `active`), and `llm_client_rag_fusion_latency_ms` / input/output/overlap gauges. Checkpoint and LLM usage metrics are also exposed via `/metrics`.

### Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| `rag_query` always returns empty chunks | No documents for the `user_id`/collection; BM25 query config mismatch; no vector store for `vector` strategy; PostgreSQL unavailable. Check `documents` rows, `user_id` UUID, `/health`, and service logs. |
| Hybrid runs only keyword search | `VECTOR_STORE_KIND=none` or vector store/embedding import failed; logs contain "degrading to BM25-only" or "vector store disabled". Install the vector extra and verify embeddings. |
| Reranker adds latency or logs fallbacks | BGE model missing/unreadable (`RERANKER_MODEL_DIR`/download), incompatible device (`cuda` unavailable), Cohere key/timeout errors. Run the model download script; check `llm_client_reranker_fallback_count`. |
| Reranker silently has no effect | `RERANKER_ENABLED=false`, `RERANKER_TOP_K` larger than candidate list, or all rerankers fail and identity fallback is used; inspect scores/logs. |
| Semantic cache never hits | Cache disabled, missing OpenAI key/embeddings, chunks lack document IDs, embeddings changed, or similarity below threshold. Run `probe_semantic_cache.py`; lower threshold carefully and validate stale behavior. |
| Documents ingested but stale results after update/delete | Update/delete vector chunk cleanup is best-effort/placeholder; in vector-enabled setups re-index/reconcile the collection. Also ensure `content_hash`-deduplicated content is not shared across tenants. |
| Russian/other-language queries miss documents | Generated `tsvector` and migration indexes are English; query config alone does not rebuild them. Add a language-specific generated column/index migration and verify query-side configuration. |
| Duplicate content returns a different document ID | Global unique `content_hash` upserts conflict; maintain your own `source_uri -> document_id` map or query the DB instead of trusting the returned new ID on conflict. |
| `web_search` startup fails | `web_search` is in `TOOLS_ENABLED` but `TAVILY_API_KEY` is empty (validation fails fast); either set the key or remove the tool. |
| Service fails at startup in prod | `ENVIRONMENT=prod` requires `FORENSIC_STREAM_ENABLED=true` and `ADMIN_TOKEN`; see [validation rules](../ENV.md#validation-rules). |
| Chat returns placeholder response with `LLM_PROVIDER=ollama` | Ollama is not fully wired into `LLMProviderFactory` in this revision; use OpenAI/custom/ZAI/Anthropic for the service, or the ReAct pilot for local experiments. |

### Security and governance checklist

- Treat `/documents`, `/sessions/*`, `/artifacts/*`, and the MCP preview as internal APIs: there is no built-in user authentication or per-document authorization in this codebase. Put an authenticating reverse proxy/API gateway in front and restrict network exposure.
- Use true UUID tenant keys and separate deployments if strict tenant isolation is required; current BM25 user filtering does not equal RBAC, and vector retrieval is unfiltered.
- Keep `.env` and provider keys out of source control; use a secrets manager in production. Never log API keys; the operational writer masks/limits fields, but review custom integrations.
- In production, leave `FORENSIC_STREAM_ENABLED=true`, use `KMS_PROVIDER=vault` with a scoped token, and verify S3 access-log ingestion/allowlist/alerting (`ACCESS_LOG_INGEST_ENABLED`, `S3_ACCESS_LOG_ALLOWLIST`, `SECURITY_ALERT_WEBHOOK_URL`).
- Back up PostgreSQL, MinIO buckets and Redis persistence according to your retention policy; `scripts/stop.ps1`/`docker compose down` preserve volumes, while `docker compose down -v` destroys them.
- Validate data-retention and privacy rules before sending corporate content to cloud LLM/embedding/Tavily providers; for offline deployments use local embeddings and avoid cache/facts features that call OpenAI directly until adapted.

---

## Current limitations and extension points

The following are known boundaries of this revision, documented so that expectations match the implementation:

1. **No built-in enterprise connectors or file parsing.** Ingestion is text JSON; build connectors/parsers outside OriaAI and call the API.
2. **Tenancy/auth are incomplete.** `user_id` is a UUID owner key used by BM25; there is no API auth or vector metadata filter. Add gateway auth/RBAC and per-tenant filtering before multi-tenant production use.
3. **Language configuration is partial.** `PG_TEXT_SEARCH_CONFIG` affects query-side settings in code paths that use it, but migrations hardcode English `tsvector` generation; fuzzy matching is not wired into the current retriever factory.
4. **Vector deletion is best-effort.** `DELETE /documents/{id}` reliably removes the PostgreSQL row/facts/cache references, but vector chunk cleanup is not guaranteed; reconcile or rebuild vector indexes on sync.
5. **Facts are stored but not wired into default retrieval.** `documents_facts` is indexed for future/custom retrieval; the default `RagPipeline` does not consume it when constructing context.
6. **Semantic cache uses OpenAI embeddings and requires document identifiers.** Config and Redis storage exist, but current RAG chunk outputs may not provide the IDs the cache expects; verify before relying on it.
7. **Evaluation harness is synthetic.** Live-corpus evaluation requires the extension described above.
8. **Ollama is a pilot, not a complete provider.** ReAct/hybrid tool-calling adapters and the pilot script exist; full Ollama integration is roadmapped.
9. **Slow export formats and MCP websocket transport are preview/placeholders.**
10. **Inline citations contain previews.** `RagPipeline` returns 200-character previews; for long-form grounded answers considered adding a full-text context stage or adjusting the output contract.

---

## Related files

- [`ENV.md`](../ENV.md) — every environment variable, default, validation rule, and wiring note
- [`.env.example`](../.env.example) — annotated template
- [`src/llm_client/rag/`](../src/llm_client/rag) — pipeline, config, retrieval, rerankers, evaluation
- [`src/llm_client/agent/`](../src/llm_client/agent) — graph, tools, service endpoints, router, tool-calling adapter
- [`src/llm_client/ui/`](../src/llm_client/ui) — Streamlit UI, settings panel, auto-cancel
- [`scripts/`](../scripts) — A/B tests, probes, model downloads, start/stop helpers
- [`migrations/`](../migrations) — PostgreSQL schema chain (documents, tsvector, facts)
- [`docs/`](../docs) — architecture decision records and full project documentation
