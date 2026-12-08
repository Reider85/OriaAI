"""Agent-service — FastAPI app with SSE streaming and LangGraph agent (AG-0..AG-4).

Provides the real backend for the UI (replaces mock_agent_service.py).
Routes: /health, /chat (202 async graph launch), /stream (SSE token stream),
/sessions/{id}/cancel (delegates to ADR-013 control-plane),
/artifacts/{artifact_id} (file download, AG-4).

AG-1 wires the LangGraph agent graph into /chat and /stream.
AG-2 replaces the mock LLM with LLMProviderFactory.
AG-3 implements the full SSE event protocol: token / metadata / artifact_ready /
cancelled / error / done, plus an RFC 8895 heartbeat comment line.
AG-4 adds the file_export tool and the artifact download endpoint.
H-4 extends the protocol for the Phase 2 tool lifecycle with tool_call,
tool_result and retrieved_docs, consumed by the UI tool-call preview (G-1),
the RAG citations panel (G-2) and the web search results panel (G-3).
"""

import asyncio
import hashlib
import json
import logging
import uuid
from typing import Any, cast
from uuid import UUID, uuid4

from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from langchain_core.messages import HumanMessage, ToolMessage
from prometheus_client.registry import Collector
from pydantic import BaseModel, Field

from redis import asyncio as aioredis

from ..config import DEFAULT_TOOLS_ENABLED as _DEFAULT_TOOLS_ENABLED
from ..config import Settings
from ..orchestration.checkpointers.factory import generate_thread_id
from ..security.pii_detector import PIIDetectionResult
from ..storage.factory import create_file_storage
from ..transport.cancel import CancellationTokenRegistry
from ..transport.endpoint import build_cancel_router, get_session_state
from ..transport.publisher import CancelPublisher
from ..transport.runtime_context import (
    SessionRuntimeContext,
    delete_runtime_context,
    get_runtime_registry,
    save_runtime_context,
)
from ..transport.subscriber import CancelSubscriber
from .artifacts import load_artifact_meta
from .cycle_detection import IterationMonitor
from .graph import (
    RAG_QUERY_TOOL,
    GraphCancelled,
    GraphInvokeTimeout,
    _partial_answer,
    build_agent_graph,
    normalise_query,
)
from .message_store import (
    detection_to_columns,
    ensure_chat_parents,
    insert_message,
)
from .provider import LLMProviderFactory
from .router import RoutingPolicy, get_llm_router, should_route_via_router
from .tools import file_export, rag_query, web_search

# Prometheus default registry used by /metrics (F-2).
_PROMETHEUS_DEFAULT_REGISTRY: Any | None = None
try:
    from prometheus_client import REGISTRY as _PROMETHEUS_DEFAULT_REGISTRY
except ImportError:  # pragma: no cover — prometheus_client is a hard dependency
    _PROMETHEUS_DEFAULT_REGISTRY = None

logger = logging.getLogger(__name__)

# ── SSE protocol constants (AG-3, ADR-007) ────────────────────────────────────

#: Seconds of queue idleness before a heartbeat comment line is emitted.
#: Kept well under the 60 s idle timeout typical of reverse proxies.
HEARTBEAT_INTERVAL_SECONDS = 15.0

#: Keys used for the out-of-band control chunks pushed onto the session queue.
#: Graph payload chunks are keyed by node name, so these can never collide.
CHUNK_KEY_ERROR = "_error"
CHUNK_KEY_METADATA = "_metadata"
CHUNK_KEY_CANCELLED = "_cancelled"

#: Synthetic ``tool_call_id`` for retrieval performed by the rag_retriever node
#: (H-4). The node is not an LLM tool call, so no real id exists; the UI keys
#: its tool-call previews by id, so one stable id is synthesised per stream to
#: carry the ``retrieved_docs`` event.
RAG_RETRIEVER_TOOL_CALL_ID = "rag-retriever"

#: Known LangGraph node names used as a heuristic when classifying astream chunks.
_KNOWN_GRAPH_NODES = frozenset({"planner", "final_answer", "tool_executor", "rag_retriever"})


# ── SSE helper (reused in AG-3) ───────────────────────────────────────────────


def format_sse_event(event: str, data: Any) -> str:
    """Format a single SSE event per RFC 8895.

    Returns ``event: <event>\\ndata: <payload>\\n\\n``.
    ``data`` is JSON-serialised when dict/list, otherwise str(data).
    """
    if isinstance(data, (dict, list)):
        payload = json.dumps(data, separators=(",", ":"))
    else:
        payload = str(data)
    return f"event: {event}\ndata: {payload}\n\n"


def _resolve_model(settings: Settings, provider: str) -> str:
    """Return the configured model name for *provider*.

    Phase 2: supports OpenAI, CUSTOM-OPENAI, ZAI, with provider-specific model fields.
    Phase 3: normalize provider case (Settings stores uppercase).
    """
    # Normalize provider case (Settings stores uppercase, tests may use lowercase)
    provider_key = provider.upper()
    match provider_key:
        case "ANTHROPIC":
            return settings.anthropic_model
        case "CUSTOM-OPENAI":
            return settings.custom_openai_model
        case "ZAI":
            return settings.zai_model
        case _:
            return settings.openai_model


def format_metadata_payload(
    message_id: str,
    detection: PIIDetectionResult,
) -> dict[str, Any]:
    """Build the ``event: metadata`` payload for a user message (ADR-014).

    Only entity *types* and character spans are exposed — never the PII text
    itself (D-5). ``PIIEntity`` is a frozen dataclass, so it is normalised to
    plain JSON-serialisable dicts here.
    """
    return {
        "message_id": message_id,
        "pii_score": detection.score,
        "pii_entities": [
            {"type": e.type, "start": e.start, "end": e.end} for e in detection.entities
        ],
    }


# ── Request / Response models ─────────────────────────────────────────────────


class ChatRequest(BaseModel):
    message: str
    user_id: str | None = Field(default=None)
    settings: dict | None = Field(default=None)


class ChatResponse(BaseModel):
    status: str
    session_id: str


class ContextClearedResponse(BaseModel):
    status: str
    session_id: str


class DocumentIngestRequest(BaseModel):
    user_id: str
    content: str
    source_type: str = "api"
    source_uri: str | None = None
    metadata: dict | None = None


class DocumentIngestResponse(BaseModel):
    document_id: str
    status: str  # indexed | partial
    bm25_indexed: bool
    vector_indexed: bool | None


class DocumentUpdateRequest(BaseModel):
    content: str
    source_type: str = "api"
    source_uri: str | None = None
    metadata: dict | None = None


class DocumentUpdateResponse(BaseModel):
    document_id: str
    status: str  # updated | partial
    bm25_indexed: bool
    vector_indexed: bool | None


# ── In-memory session store (Phase 1 placeholder for graph state) ─────────────

_sessions: dict[str, dict[str, Any]] = {}

# ── Tool registry (H-3) ────────────────────────────────────────────────────────

#: All Phase 2 tools available to the agent, keyed by the name the UI uses in
#: ``settings['tools_enabled']``. Unknown names are ignored rather than raising so
#: that a stale client build cannot 500 the chat endpoint.
TOOL_REGISTRY: dict[str, Any] = {
    "file_export": file_export,
    "web_search": web_search,
    "rag_query": rag_query,
}

#: Tool set used when the request omits ``settings['tools_enabled']`` entirely.
# Re-export from config for backwards compatibility; actual value is in module-level DEFAULT_TOOLS_ENABLED
DEFAULT_TOOLS_ENABLED: tuple[str, ...] = _DEFAULT_TOOLS_ENABLED


def resolve_tools(settings: dict[str, Any] | None) -> list[Any]:
    """Resolve the enabled tool list from the request settings payload (G-4).

    ``settings['tools_enabled']`` selects a subset of ``TOOL_REGISTRY``. An
    explicit empty list means "no tools" and is honoured as such — it is
    distinct from omitting the key, which falls back to ``DEFAULT_TOOLS_ENABLED``.
    """
    enabled = settings.get("tools_enabled") if settings else None
    if enabled is None:
        enabled = DEFAULT_TOOLS_ENABLED

    if not isinstance(enabled, (list, tuple)):
        logger.warning(
            "settings['tools_enabled'] is %s, not a list — using defaults", type(enabled).__name__
        )
        enabled = DEFAULT_TOOLS_ENABLED

    tools: list[Any] = []
    for name in enabled:
        tool = TOOL_REGISTRY.get(name)
        if tool is None:
            logger.warning("Unknown tool in settings['tools_enabled']: %r — ignoring", name)
            continue
        tools.append(tool)
    return tools


def _resolve_router_policy(request_settings: dict[str, Any]) -> RoutingPolicy:
    """Extract and validate router policy from request settings.
    
    Args:
        request_settings: settings payload from UI request body
        
    Returns:
        RoutingPolicy enum value, validated against allowed values.
        Falls back to global default if missing/invalid with warning.
    """
    from ..config import settings
    
    policy_value = request_settings.get("router_policy")
    
    if policy_value is None:
        logger.warning(
            "No router policy in request settings, using global default: %s",
            settings.llm_router_default_policy
        )
        return RoutingPolicy(settings.llm_router_default_policy)
    
    try:
        policy = RoutingPolicy(policy_value)
        logger.debug("Using per-request router policy: %s", policy)
        return policy
    except ValueError:
        logger.warning(
            "Invalid router policy %r in request settings, using global default: %s",
            policy_value, settings.llm_router_default_policy
        )
        return RoutingPolicy(settings.llm_router_default_policy)


# ── Graph runtime context (C-6 forensic cancel fields) ───────────────────────


def _message_key(message: Any) -> str:
    mid = getattr(message, "id", None)
    return str(mid) if mid else str(id(message))


def _content_byte_size(content: Any) -> int | None:
    if isinstance(content, str):
        return len(content.encode("utf-8")) if content else None
    return None


def _update_runtime_from_chunk(
    runtime: SessionRuntimeContext,
    chunk: Any,
    seen_message_keys: set[str],
) -> SessionRuntimeContext:
    """Fold a ``graph.astream`` update chunk into the session runtime snapshot."""
    if not isinstance(chunk, dict):
        return runtime

    for key, value in chunk.items():
        if key.startswith("_") or not isinstance(value, dict):
            continue
        if (
            key not in _KNOWN_GRAPH_NODES
            and "messages" not in value
            and "final_answer" not in value
        ):
            continue

        runtime.last_node_executed = key

        messages = value.get("messages")
        if isinstance(messages, list) and messages:
            for msg in messages:
                seen_message_keys.add(_message_key(msg))
            runtime.messages_count = len(seen_message_keys)
            last = messages[-1]
            size = _content_byte_size(getattr(last, "content", None))
            if size is not None:
                runtime.partial_answer_size_bytes = size

        final_answer = value.get("final_answer")
        if isinstance(final_answer, str) and final_answer:
            runtime.partial_answer_size_bytes = _content_byte_size(final_answer)

    return runtime


def _seed_runtime_from_state(state: dict[str, Any]) -> tuple[SessionRuntimeContext, set[str]]:
    messages = state.get("messages") or []
    seen = {_message_key(m) for m in messages}
    runtime = SessionRuntimeContext(messages_count=len(seen))
    if messages:
        last = messages[-1]
        runtime.partial_answer_size_bytes = _content_byte_size(getattr(last, "content", None))
    return runtime, seen


# ── Application factory ───────────────────────────────────────────────────────


def create_agent_app(_settings: Settings | None = None) -> FastAPI:
    """Build and wire the agent-service FastAPI application.

    Uses the same Redis instance and cancel control-plane as the main API
    (api.py) but runs as a separate process (Principle #19).
    """
    from ..config import settings as default_settings

    settings = _settings or default_settings

    redis_url = settings.redis_url
    redis_client = aioredis.from_url(redis_url, decode_responses=True)

    registry = CancellationTokenRegistry()
    publisher = CancelPublisher(redis_client)
    state = get_session_state()
    runtime_registry = get_runtime_registry()

    # ── ADR-014 dual-stream logging (cancel events + C-6 forensic fields) ────
    from ..observability.forensic_writer import ForensicStreamWriter, build_forensic_writer
    from ..observability.kms_provider import (
        KMSKeyProvider,
        LocalDevKeyProvider,
        VaultTransitKeyProvider,
    )
    from ..observability.operational_writer import build_operational_writer
    from ..security.pii_detector import PIIDetector

    pii_detector = PIIDetector(
        spacy_model=settings.pii_detector_spacy_model,
        enabled=settings.pii_detector_enabled,
    )

    forensic_writer: ForensicStreamWriter | None = None
    kms_provider: KMSKeyProvider | None = None
    if settings.forensic_stream_enabled:
        if settings.kms_provider == "vault":
            kms_provider = VaultTransitKeyProvider(
                settings.vault_addr, settings.vault_token, settings.vault_transit_key
            )
            logger.info("KMS provider: Vault transit (%s)", settings.vault_transit_key)
        else:
            kms_provider = LocalDevKeyProvider()

        forensic_writer = build_forensic_writer(settings, kms_provider)
    else:
        logger.warning("Forensic stream disabled — dev mode")

    # ── S3 access logs → forensic stream (Block E-4, BUG-MVP-03) ─────────────
    access_log_ingestor = None
    if forensic_writer is not None and settings.access_log_ingest_enabled:
        from ..observability.access_log_ingestor import AccessLogIngestor
        from ..storage.s3 import S3CompatibleStorage

        # E-4: logs land in the forensic bucket under _access_logs/ (prod AWS S3
        # server access logging target); the ingestor polls that prefix.
        _ingest_s3 = S3CompatibleStorage(
            endpoint=settings.s3_endpoint,
            access_key=settings.s3_access_key,
            secret_key=settings.s3_secret_key,
            bucket=settings.s3_forensic_bucket,
        )
        _allowlist = [v.strip() for v in settings.s3_access_log_allowlist.split(",") if v.strip()]
        access_log_ingestor = AccessLogIngestor(
            forensic_writer=forensic_writer,
            s3_client=_ingest_s3,
            bucket=settings.s3_forensic_bucket,
            poll_interval_seconds=settings.access_log_poll_interval_seconds,
            allowlist=_allowlist,
            security_webhook_url=settings.security_alert_webhook_url or None,
        )

    operational_writer = build_operational_writer(settings, pii_detector)

    async def _on_cancel_event(event: dict) -> None:
        await operational_writer.write(
            {
                "event_type": event["event_type"],
                "session_id": event["session_id"],
                "user_id": "[MASKED]" if event.get("user_id") else None,
                "reason": event["reason"],
                "timestamp": event["timestamp"],
            }
        )
        if forensic_writer is not None:
            await forensic_writer.write(event)

    def _session_context_provider(session_id: str) -> dict[str, Any] | None:
        ctx = runtime_registry.get(session_id)
        return ctx.to_dict() if ctx is not None else None

    subscriber = CancelSubscriber(
        redis_client,
        registry,
        cancel_event_handler=_on_cancel_event,
        session_context_provider=_session_context_provider,
    )

    # Shared asyncpg pool for checkpointing + RAG/indexing (ADR-010 / ADR-020).
    # Created at startup time (not at factory time to avoid event loop affinity issues).
    # Will be recreated on startup if needed.
    pg_pool = None

    # Build checkpointer for ADR-010 (reuses the shared pool when available)
    from ..orchestration.checkpointers.factory import build_checkpointer

    checkpointer_bundle = build_checkpointer(
        settings,
        operational_writer=None,
        pg_pool=pg_pool,
    )
    if pg_pool is None:
        pg_pool = checkpointer_bundle.pg_pool

    # BM25 index builder + optional vector writer (ingestion API)
    from ..rag.indexing import BM25IndexBuilder
    from ..rag.retrieval.vector_store_factory import get_vector_writer

    bm25_indexer = (
        BM25IndexBuilder(pg_pool, text_search_config=settings.pg_text_search_config)
        if pg_pool is not None
        else None
    )
    vector_writer = None
    try:
        vector_writer = get_vector_writer(settings)
    except Exception as exc:  # noqa: BLE001 — ingestion degrades to BM25-only
        logger.warning("Vector writer unavailable: %s", exc)

    app = FastAPI(title="LLM Client — agent-service", version="0.1.0")

    # CORS middleware for cross-origin requests from Streamlit UI
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:8501", "http://127.0.0.1:8501"],
        allow_methods=["POST"],
        allow_headers=["Content-Type"],
        allow_credentials=False,
    )

    app.state.redis = redis_client
    app.state.registry = registry
    app.state.subscriber = subscriber
    app.state.pii_detector = pii_detector
    app.state.pg_pool = pg_pool
    app.state.bm25_indexer = bm25_indexer
    app.state.vector_writer = vector_writer
    app.state.operational_writer = operational_writer
    app.state.forensic_writer = forensic_writer
    app.state.access_log_ingestor = access_log_ingestor
    # Store checkpointer resources for lifecycle management
    app.state.checkpointer_bundle = checkpointer_bundle

    # ── Cancel endpoint (ADR-013) ────────────────────────────────────────────
    app.include_router(build_cancel_router(publisher, state))

    # ── MCP Server preview (ADR-004 acceleration Phase 3) ───────────────────
    if settings.mcp_server_enabled:
        from ..mcp.server import McpServer
        from ..mcp.tool_registry import get_exposed_tool_registry, register_default_tools

        register_default_tools()
        mcp_server = McpServer(app, get_exposed_tool_registry())
        mcp_server.mount()
        logger.info("MCP Server preview enabled at /mcp/*")

    # ── Routes ───────────────────────────────────────────────────────────────

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/metrics")
    async def metrics() -> Response:
        """Prometheus exposition for Phase 2 control-point dashboards (F-2)."""
        from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

        from ..observability.llm_metrics import REGISTRY as llm_metrics_registry
        from ..orchestration.checkpointers.metrics import default_checkpoint_metrics
        from ..rag.metrics import default_reranker_metrics

        parts: list[bytes] = []
        seen: set[int] = set()
        for source in (
            _PROMETHEUS_DEFAULT_REGISTRY,
            default_checkpoint_metrics,
            default_reranker_metrics,
            llm_metrics_registry,
        ):
            if source is None:
                continue
            registry = getattr(source, "registry", source)
            if id(registry) in seen:
                continue
            seen.add(id(registry))
            try:
                parts.append(generate_latest(cast(Collector, registry)))
            except Exception as exc:  # noqa: BLE001 — never break /metrics on one bad collector
                logger.debug("Skipping prometheus registry in /metrics: %s", exc)
                continue

        return Response(
            content=b"\n".join(parts),
            media_type=CONTENT_TYPE_LATEST,
        )

    # ── Admin endpoints (ADR-015 CostGuard) ────────────────────────────────────
    @app.post("/admin/cost-guard/reset")
    async def reset_cost_guard(admin_token: str = Header(default="")):
        """Admin-only: reset monthly budget."""
        if not settings.admin_token or admin_token != settings.admin_token:
            raise HTTPException(status_code=403, detail="invalid admin token")
        from .cost_guard import get_cost_guard

        await get_cost_guard().reset_monthly()
        return {"status": "ok", "spent_usd": 0.0}

    @app.get("/admin/cost-guard/status")
    async def cost_guard_status(admin_token: str = Header(default="")):
        """Admin-only: get cost guard status."""
        if not settings.admin_token or admin_token != settings.admin_token:
            raise HTTPException(status_code=403, detail="invalid admin token")
        from .cost_guard import get_cost_guard

        g = get_cost_guard()
        return {
            "spent_usd": g._router._spent_usd,
            "budget_usd": g._router._budget,
            "ratio": g._router._spent_usd / g._router._budget if g._router._budget else 0,
            "over_budget": g.is_over_budget(),
            "remaining_usd": g.remaining_budget(),
            "month_start": g.month_start().isoformat(),
        }

    @app.post(
        "/sessions/{session_id}/chat",
        response_model=ChatResponse,
        status_code=202,
    )
    async def start_chat(session_id: str, body: ChatRequest) -> ChatResponse:
        # Register cancellation token and subscribe to Redis cancel channel
        token = registry.register(session_id)
        await app.state.subscriber.subscribe(session_id)

        # Activate session in lifecycle tracker
        state.activate(session_id)

        # Build initial graph state
        model_name = _resolve_model(settings, settings.llm_provider)
        initial_state: dict[str, Any] = {
            "messages": [HumanMessage(body.message)],
            "user_id": body.user_id or "anonymous",
            "session_id": session_id,
            "provider": settings.llm_provider,
            "model_name": model_name,
            "iteration": 0,
            "max_iterations": 10,
            "final_answer": None,
        }

        # Select API key and base URL by provider
        provider_key = settings.llm_provider.upper()
        match provider_key:
            case "OPENAI":
                api_key = settings.openai_api_key
                base_url = None
            case "CUSTOM-OPENAI":
                api_key = settings.custom_openai_api_key
                base_url = settings.custom_openai_base_url
            case "ZAI":
                api_key = settings.zai_api_key
                base_url = settings.zai_base_url
            case "ANTHROPIC":
                api_key = settings.anthropic_api_key
                base_url = None
            case _:
                # Fallback for non-implemented providers (ollama in Phase 4)
                api_key = settings.openai_api_key
                base_url = None

        # Resolve tool set from the UI settings panel (G-4). Omitting
        # ``tools_enabled`` keeps the full Phase 2 tool set; an explicit subset
        # (including an empty one) disables the tools left out.
        request_settings: dict[str, Any] = body.settings or {}
        enabled_tools = resolve_tools(request_settings)

        # Create LLM via LLMRouter if enabled, otherwise use provider factory (C-6)
        if should_route_via_router(settings):
            # Use LLMRouter for intelligent routing
            router = get_llm_router()
            
            # Compute routing decision
            decision = await router.route(
                policy=_resolve_router_policy(request_settings),
                request_id=session_id,
            )
            
            # Create LLM via router
            llm = await router.create_llm(decision)
            
            # Shadow mode: log routing decision for observability
            if settings.llm_router_shadow_mode:
                await router.route_shadow(
                    actual_provider=settings.llm_provider,
                    actual_model=model_name,
                    request_id=session_id,
                )
            
            logger.info(
                "LLMRouter decision: provider=%s model=%s policy=%s reason=%s",
                decision.provider,
                decision.model,
                decision.policy,
                decision.reason,
            )
        else:
            # Phase 1/2 behavior: direct LLMProviderFactory.create()
            try:
                # Add OryaSecurity proxy settings for ZAI provider
                if settings.llm_provider == "ZAI" and settings.orya_proxy_url:
                    llm = LLMProviderFactory.create(
                        provider=settings.llm_provider,
                        model=model_name,
                        api_key=api_key,
                        base_url=base_url,
                        orya_proxy_url=settings.orya_proxy_url,
                        orya_proxy_key=settings.orya_proxy_key if settings.orya_proxy_key else None,
                    )
                else:
                    llm = LLMProviderFactory.create(
                        provider=settings.llm_provider,
                        model=model_name,
                        api_key=api_key,
                        base_url=base_url,
                    )
            except NotImplementedError:
                # Fallback for non-implemented providers (anthropic/ollama in Phase 1)
                from langchain_core.language_models import FakeListChatModel

                llm = FakeListChatModel(
                    responses=["Provider not yet implemented. Using placeholder response."]
                )

        # Build iteration monitor for cycle detection
        monitor = IterationMonitor()

        # Compile and build the graph (AG-4: file_export tool wired in)
        # Phase 2: rag_query tool added, rag_pipeline enables rag_retriever node
        rag_pipeline = None
        try:
            from ..rag.pipeline_singleton import get_pipeline_for_request

            rag_pipeline = await get_pipeline_for_request(
                settings,
                request_settings,
                getattr(app.state, "pg_pool", None),
            )
        except (ImportError, ValueError, RuntimeError) as exc:
            logger.debug("RAG pipeline not available (%s) — rag_retriever disabled", exc)

        graph = build_agent_graph(
            llm,
            token=token,
            tools=enabled_tools,
            monitor=monitor,
            checkpointer=checkpointer_bundle.checkpointer,
            rag_pipeline=rag_pipeline,
            settings=request_settings,
            llm_invoke_timeout_s=settings.llm_invoke_timeout_seconds,
            provider=settings.llm_provider,
            model=model_name,
            tool_calling_mode=request_settings.get("tool_calling_mode"),
        )

        # Queue for streaming chunks from background task to SSE generator
        queue: asyncio.Queue[Any] = asyncio.Queue()

        # ── PII metadata (AG-3) ──────────────────────────────────────────────
        # The metadata marker is enqueued *before* the graph task is created, so
        # the generator is guaranteed to observe it first. Detection itself runs
        # concurrently in a worker thread (PIIDetector.detect is synchronous) and
        # resolves the future, so it never delays the LLM call nor blocks the loop.
        user_message = initial_state["messages"][0]
        message_id = user_message.id or uuid4().hex
        metadata_future: asyncio.Future[PIIDetectionResult] = (
            asyncio.get_running_loop().create_future()
        )
        await queue.put({CHUNK_KEY_METADATA: metadata_future})

        if settings.pii_metadata_enabled:

            async def _detect_metadata() -> None:
                try:
                    result = await asyncio.to_thread(pii_detector.detect, body.message)
                except Exception:
                    logger.exception("PII detection failed for session %s", session_id)
                    result = PIIDetectionResult(score=0.0, entities=[])
                if not metadata_future.done():
                    metadata_future.set_result(result)

            asyncio.create_task(_detect_metadata())
        else:
            # Metadata disabled — resolve immediately with a zero score (D-1 no-op).
            metadata_future.set_result(PIIDetectionResult(score=0.0, entities=[]))

        # Persist user message after PII detection completes
        async def _persist_user_message() -> None:
            try:
                detection = await metadata_future
                score, entities = detection_to_columns(detection, settings.pii_metadata_enabled)

                # Ensure parents and get UUIDs
                _, session_uuid = await ensure_chat_parents(
                    pool=app.state.pg_pool,
                    user_key=body.user_id or "anonymous",
                    session_key=session_id,
                    provider=settings.llm_provider,
                    model_name=model_name,
                )

                # Insert user message with PII metadata
                message_uuid = uuid.UUID(message_id) if len(message_id) == 32 else uuid.uuid4()
                await insert_message(
                    pool=app.state.pg_pool,
                    message_id=message_uuid,
                    session_id=session_uuid,
                    role="user",
                    content=body.message,
                    pii_score=score,
                    pii_entities=entities,
                )
                logger.debug("Persisted user message %s with PII score %s", message_id, score)

            except Exception:
                logger.exception("Failed to persist user message for session %s", session_id)
                # Never fail the chat due to persistence errors

        asyncio.create_task(_persist_user_message())

        async def _run_graph() -> None:
            """Execute graph.astream in background, push chunks to queue."""
            runtime, seen_message_keys = _seed_runtime_from_state(initial_state)
            runtime_registry.set(session_id, runtime)
            await save_runtime_context(redis_client, session_id, runtime)

            # Buffer for assistant/tool messages to persist at completion
            assistant_content = []
            tool_messages = []

            try:
                # Use thread_id for checkpointing if checkpointer is available
                config: dict[str, Any] = (
                    {"configurable": {"thread_id": generate_thread_id(session_id)}}
                    if checkpointer_bundle.checkpointer
                    else {}
                )

                # Pass token via config for in-flight cancellation
                configurable = config.get("configurable")
                if not isinstance(configurable, dict):
                    configurable = {}
                    config["configurable"] = configurable
                configurable["cancel_token"] = token

                # Register task cancellation for belt-and-suspenders
                async def _abort_graph_task() -> None:
                    if not task.done():
                        task.cancel()

                token.on_cancel(_abort_graph_task)

                async for chunk in graph.astream(initial_state, config=config):
                    _update_runtime_from_chunk(runtime, chunk, seen_message_keys)
                    runtime_registry.set(session_id, runtime)
                    await save_runtime_context(redis_client, session_id, runtime)
                    await queue.put(chunk)

                    # Extract assistant/tool messages for persistence
                    for msg in _iter_stream_messages(chunk):
                        if isinstance(msg, ToolMessage):
                            tool_messages.append(
                                {
                                    "tool_call_id": str(getattr(msg, "tool_call_id", "") or ""),
                                    "tool_name": getattr(msg, "name", None) or "unknown",
                                    "text": str(msg.content) if msg.content else "",
                                }
                            )
                        elif hasattr(msg, "content"):
                            content = msg.content if hasattr(msg, "content") else str(msg)
                            if isinstance(content, list):
                                # Content blocks (LangChain v1): concatenate plain text parts
                                content = "".join(
                                    part.get("text", "")
                                    for part in content
                                    if isinstance(part, dict) and part.get("type") == "text"
                                )
                            if content:
                                assistant_content.append(content)

            except GraphCancelled as exc:
                logger.info("Graph cancelled for session %s: %s", session_id, exc.reason)
                # Put cancelled event with partial answer
                partial_answer = _partial_answer(initial_state)
                cancelled_payload = {"reason": exc.reason}
                if partial_answer:
                    cancelled_payload["final_answer"] = partial_answer
                    runtime.partial_answer_size_bytes = _content_byte_size(partial_answer)
                    runtime_registry.set(session_id, runtime)
                    await save_runtime_context(redis_client, session_id, runtime)
                await queue.put({CHUNK_KEY_CANCELLED: cancelled_payload})

                # Persist partial answer if available
                if partial_answer:
                    await _persist_assistant_final_answer(
                        session_id, partial_answer, runtime_registry.get(session_id)
                    )

            except GraphInvokeTimeout as exc:
                logger.warning("Graph timeout for session %s: %s", session_id, exc)
                await queue.put({CHUNK_KEY_ERROR: exc})

            except Exception as exc:
                logger.exception("Graph execution failed for session %s", session_id)
                await queue.put({CHUNK_KEY_ERROR: exc})

            finally:
                # Persist assistant final answer and tool messages
                final_answer_content = (
                    str(runtime.partial_answer_size_bytes)
                    if runtime.partial_answer_size_bytes
                    else None
                )
                if final_answer_content:
                    await _persist_assistant_final_answer(session_id, final_answer_content, runtime)

                if tool_messages:
                    await _persist_tool_messages(session_id, tool_messages)

                await queue.put(None)  # Sentinel: stream is done
                runtime_registry.clear(session_id)
                await delete_runtime_context(redis_client, session_id)

        async def _persist_assistant_final_answer(session_id: str, content: str, runtime) -> None:
            """Persist assistant final answer message."""
            try:
                # Get user and session UUIDs (already exist from user message)
                _, session_uuid = await ensure_chat_parents(
                    pool=app.state.pg_pool,
                    user_key=body.user_id or "anonymous",
                    session_key=session_id,
                    provider=settings.llm_provider,
                    model_name=model_name,
                )

                # Generate message ID for assistant response
                message_uuid = uuid.uuid4()

                await insert_message(
                    pool=app.state.pg_pool,
                    message_id=message_uuid,
                    session_id=session_uuid,
                    role="assistant",
                    content=content,
                    pii_score=None,
                    pii_entities=None,
                )
                logger.debug("Persisted assistant message %s", message_uuid)

            except Exception:
                logger.exception("Failed to persist assistant message for session %s", session_id)

        async def _persist_tool_messages(session_id: str, tool_messages: list[dict]) -> None:
            """Persist tool result messages."""
            try:
                # Get user and session UUIDs
                _, session_uuid = await ensure_chat_parents(
                    pool=app.state.pg_pool,
                    user_key=body.user_id or "anonymous",
                    session_key=session_id,
                    provider=settings.llm_provider,
                    model_name=model_name,
                )

                for tool_msg in tool_messages:
                    message_uuid = uuid.uuid4()
                    await insert_message(
                        pool=app.state.pg_pool,
                        message_id=message_uuid,
                        session_id=session_uuid,
                        role="tool",
                        content=tool_msg["text"],
                        pii_score=None,
                        pii_entities=None,
                    )
                logger.debug(
                    "Persisted %d tool messages for session %s", len(tool_messages), session_id
                )

            except Exception as exc:
                if isinstance(exc, GraphInvokeTimeout):
                    logger.warning("Graph timeout for session %s: %s", session_id, exc)
                else:
                    logger.exception("Failed to persist tool messages for session %s", session_id)
                    logger.exception("Graph execution failed for session %s", session_id)
                await queue.put({CHUNK_KEY_ERROR: exc})
            finally:
                await queue.put(None)  # Sentinel: stream is done
                runtime_registry.clear(session_id)
                await delete_runtime_context(redis_client, session_id)

        # Set request-level RAG overrides for tools
        from ..rag.pipeline_singleton import reset_rag_request_overrides, set_rag_request_overrides

        _ov_token = set_rag_request_overrides(request_settings or None)
        try:
            task = asyncio.create_task(_run_graph())
        finally:
            # Reset in parent context (task already copied the context)
            reset_rag_request_overrides(_ov_token)

        _sessions[session_id] = {
            "message": body.message,
            "user_id": body.user_id,
            "task": task,
            "queue": queue,
            "token": token,
            "subscriber": subscriber,
            "message_id": message_id,
        }

        logger.info("Chat started for session %s (graph launched)", session_id)
        return ChatResponse(status="ok", session_id=session_id)

    @app.get("/sessions/{session_id}/stream")
    async def stream_tokens(session_id: str) -> StreamingResponse:
        return StreamingResponse(
            _stream_generator(session_id),
            media_type="text/event-stream",
        )

    @app.delete(
        "/sessions/{session_id}/context",
        response_model=ContextClearedResponse,
        status_code=200,
    )
    async def clear_context(session_id: str) -> ContextClearedResponse:
        # Clear checkpointer thread if available
        checkpointer = app.state.checkpointer_bundle.checkpointer
        if checkpointer is not None:
            thread_id = generate_thread_id(session_id)
            await checkpointer.adelete_thread(thread_id)

        # Clear in-memory session state
        _sessions.pop(session_id, None)

        return ContextClearedResponse(status="context_cleared", session_id=session_id)

    # ── Artifact download (AG-4) ──────────────────────────────────────────────

    _MIME_BY_EXT = {
        ".md": "text/markdown",
        ".txt": "text/plain",
        ".pdf": "application/pdf",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".odt": "application/vnd.oasis.opendocument.text",
        ".xls": "application/vnd.ms-excel",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    }

    @app.get("/artifacts/{artifact_id}")
    async def get_artifact(artifact_id: str) -> Any:
        storage = create_file_storage()
        meta = await load_artifact_meta(storage, artifact_id)
        if meta is None:
            return JSONResponse({"error": "Artifact not found"}, status_code=404)

        status = meta.get("status")
        if status == "generating":
            return JSONResponse(
                {"error": "Artifact is still generating", "status": "generating"},
                status_code=503,
            )

        s3_key = str(meta.get("s3_key", ""))
        if not s3_key:
            return JSONResponse({"error": "Artifact metadata invalid"}, status_code=404)

        try:
            content = await storage.get(s3_key)
        except FileNotFoundError:
            return JSONResponse({"error": "Artifact data not found"}, status_code=404)

        from pathlib import Path as _Path

        ext = _Path(s3_key).suffix.lower()
        media_type = _MIME_BY_EXT.get(ext, "application/octet-stream")
        filename = str(meta.get("filename", _Path(s3_key).name))
        return Response(
            content=content,
            media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    # ── Document ingestion (ADR-020 / D-2) ──────────────────────────────────

    @app.post("/documents", response_model=DocumentIngestResponse, status_code=201)
    async def ingest_document(body: DocumentIngestRequest) -> Any:
        """Index a document into BM25 (and vector store when configured)."""
        indexer = getattr(app.state, "bm25_indexer", None)
        if indexer is None:
            return JSONResponse(
                {"error": "Document indexing unavailable — pg_pool not wired"},
                status_code=503,
            )

        pool = getattr(app.state, "pg_pool", None)
        if pool is None:
            return JSONResponse(
                {"error": "Document indexing unavailable — pg_pool not wired"},
                status_code=503,
            )

        from ..rag.indexing import Document, get_facts_extractor, index_document_with_hybrid

        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO users (id) VALUES ($1) ON CONFLICT DO NOTHING",
                body.user_id,
            )

        document_id = str(uuid4())
        content_hash = hashlib.sha256(body.content.encode("utf-8")).hexdigest()
        document = Document(
            id=document_id,
            user_id=body.user_id,
            source_type=body.source_type,
            source_uri=body.source_uri,
            content_hash=content_hash,
            content=body.content,
            meta=body.metadata or {},
        )

        vector_writer = getattr(app.state, "vector_writer", None)
        facts_extractor = get_facts_extractor()
        try:
            result = await index_document_with_hybrid(
                document,
                indexer,
                vector_writer,
                facts_extractor,
            )
        except Exception as exc:
            logger.exception("Document ingestion failed for %s", document_id)
            return JSONResponse(
                {"error": f"Indexing failed: {exc}", "document_id": document_id},
                status_code=500,
            )

        status = "indexed"
        if result.get("vector_indexed") is False:
            status = "partial"

        return DocumentIngestResponse(
            document_id=document_id,
            status=status,
            bm25_indexed=bool(result.get("bm25_indexed")),
            vector_indexed=result.get("vector_indexed"),
        )

    @app.delete("/documents/{document_id}")
    async def delete_document(document_id: str) -> Any:
        """Delete a document from BM25 (and vector store when configured)."""
        indexer = getattr(app.state, "bm25_indexer", None)
        if indexer is None:
            return JSONResponse(
                {"error": "Document indexing unavailable — pg_pool not wired"},
                status_code=503,
            )

        from ..rag.indexing import BM25IndexBuilder  # noqa: F401 — re-export for tests

        pool = indexer.pg_pool
        async with pool.acquire() as conn:
            exists = await conn.fetchval("SELECT 1 FROM documents WHERE id = $1", document_id)
        if not exists:
            return JSONResponse({"error": "Document not found"}, status_code=404)

        # Phase 3: invalidate semantic cache BEFORE delete
        from ..rag.cache_invalidator import get_cache_invalidator

        await get_cache_invalidator().invalidate_doc(UUID(document_id))

        await indexer.delete_document(document_id)

        vector_writer = getattr(app.state, "vector_writer", None)
        if vector_writer is not None:
            logger.debug("Vector chunks for %s cleaned up best-effort", document_id)

        return {"status": "deleted", "document_id": document_id}

    @app.put("/documents/{document_id}", response_model=DocumentUpdateResponse)
    async def update_document(document_id: str, body: DocumentUpdateRequest) -> Any:
        """Update a document content and re-index."""
        indexer = getattr(app.state, "bm25_indexer", None)
        if indexer is None:
            return JSONResponse(
                {"error": "Document indexing unavailable — pg_pool not wired"},
                status_code=503,
            )

        vector_writer = getattr(app.state, "vector_writer", None)
        from ..rag.indexing import get_facts_extractor

        facts_extractor = get_facts_extractor()

        pool = indexer.pg_pool
        async with pool.acquire() as conn:
            # Load existing document to get user_id and check existence
            existing = await conn.fetchrow(
                "SELECT id, user_id, content_hash FROM documents WHERE id = $1",
                document_id,
            )
            if not existing:
                return JSONResponse({"error": "Document not found"}, status_code=404)

            # Phase 3: invalidate semantic cache BEFORE mutation
            from ..rag.cache_invalidator import get_cache_invalidator

            await get_cache_invalidator().invalidate_doc(UUID(document_id))

            # Delete old facts (FactsExtractor skips if facts exist)
            await conn.execute(
                "DELETE FROM documents_facts WHERE document_id = $1",
                document_id,
            )

            # Update document row
            new_content_hash = hashlib.sha256(body.content.encode("utf-8")).hexdigest()
            await conn.execute(
                """
                UPDATE documents 
                SET content = $1, content_hash = $2, indexed_at = now(), meta = $3
                WHERE id = $4
                """,
                body.content,
                new_content_hash,
                body.metadata or {},
                document_id,
            )

        # Re-index vector store (best-effort cleanup + add)
        if vector_writer is not None:
            try:
                # Best-effort cleanup: delete old chunks by document_id
                store = getattr(vector_writer, "_store", None)
                if store is not None and hasattr(store, "adelete"):
                    try:
                        await store.adelete(where={"document_id": document_id})
                        logger.debug("Cleaned up vector chunks for %s", document_id)
                    except Exception:  # noqa: BLE001
                        logger.warning("Failed to cleanup vector chunks for %s", document_id)

                # Re-index with new content
                from ..rag.indexing.models import Document

                updated_doc = Document(
                    id=document_id,
                    user_id=existing["user_id"],
                    source_type=body.source_type,
                    source_uri=body.source_uri,
                    content_hash=new_content_hash,
                    content=body.content,
                    meta=body.metadata or {},
                )
                await vector_writer(updated_doc)
                logger.info("Re-indexed vector chunks for %s", document_id)
            except Exception:  # noqa: BLE001
                logger.warning("Vector re-index failed for %s", document_id)

        # Re-extract facts (after content update)
        if facts_extractor is not None:
            try:
                from ..rag.indexing.models import Document

                updated_doc = Document(
                    id=document_id,
                    user_id=existing["user_id"],
                    source_type=body.source_type,
                    source_uri=body.source_uri,
                    content_hash=new_content_hash,
                    content=body.content,
                    meta=body.metadata or {},
                )
                await facts_extractor.extract_from_document(updated_doc, pool)
                logger.info("Re-extracted facts for %s", document_id)
            except Exception:  # noqa: BLE001
                logger.warning("Facts re-extraction failed for %s", document_id)

        # Check if vector re-index succeeded (if vector_writer exists)
        vector_indexed = True
        if vector_writer is not None:
            # TODO: Add proper vector store status check
            vector_indexed = True  # Assume success for now

        return DocumentUpdateResponse(
            document_id=document_id,
            status="updated",
            bm25_indexed=True,  # BM25 update via SQL UPDATE + auto tsvector
            vector_indexed=vector_indexed,
        )

    # ── Lifecycle ────────────────────────────────────────────────────────────

    @app.on_event("startup")
    async def _startup() -> None:
        await redis_client.ping()
        logger.info("agent-service connected to Redis at %s", redis_url)

        await operational_writer.start()
        if forensic_writer is not None:
            await forensic_writer.start()
        if access_log_ingestor is not None:
            await access_log_ingestor.start()

        # Ensure shared pg_pool exists (factory-time creation may have been skipped)
        from ..rag.pool import get_shared_pool

        if getattr(app.state, "pg_pool", None) is None:
            try:
                app.state.pg_pool = await get_shared_pool(settings)
                if app.state.bm25_indexer is None:
                    from ..rag.indexing import BM25IndexBuilder

                    app.state.bm25_indexer = BM25IndexBuilder(
                        app.state.pg_pool,
                        text_search_config=settings.pg_text_search_config,
                    )
            except Exception as exc:  # noqa: BLE001 — degrade without PG
                logger.warning("Shared pg_pool unavailable at startup: %s", exc)

        # Initialize shared RAG pipeline for rag_query tool (singleton pattern)
        try:
            from ..rag.pipeline_singleton import get_shared_pipeline

            await get_shared_pipeline(settings)
            logger.info("Shared RAG pipeline initialized for rag_query tool")
        except Exception as exc:  # noqa: BLE001 — degrade gracefully
            logger.warning("Shared RAG pipeline unavailable at startup: %s", exc)

        # Start circuit breaker metrics collector (Phase 3 ADR-015)
        try:
            from ..observability.error_rate_collector import run_collector_loop

            app.state.cb_collector_task = asyncio.create_task(run_collector_loop())
            logger.info("Circuit breaker metrics collector started")
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to start circuit breaker metrics collector: %s", exc)

        # Start flusher for PostgreSQL checkpointer (B-4)
        if (
            hasattr(checkpointer_bundle, "postgres_checkpointer")
            and checkpointer_bundle.postgres_checkpointer
        ):
            await checkpointer_bundle.postgres_checkpointer.start_flush_loop()
            logger.info("PostgreSQL checkpointer flusher started")

        # Recovery protocol (B-5): restore the PG snapshot, then replay the
        # newer Redis delta. Runs *before* the first request is accepted —
        # a request arriving first would append to a thread whose earlier
        # checkpoints have not been reconciled yet.
        await _run_checkpoint_recovery(checkpointer_bundle)

    @app.on_event("shutdown")
    async def _shutdown() -> None:
        # Stop flusher for PostgreSQL checkpointer (B-4)
        if (
            hasattr(checkpointer_bundle, "postgres_checkpointer")
            and checkpointer_bundle.postgres_checkpointer
        ):
            await checkpointer_bundle.postgres_checkpointer.stop_flush_loop()
            logger.info("PostgreSQL checkpointer flusher stopped")

        await subscriber.unsubscribe_all()
        # Ingestor first — it may still push events into the forensic writer.
        if access_log_ingestor is not None:
            await access_log_ingestor.close()
        await operational_writer.close()
        if forensic_writer is not None:
            await forensic_writer.close()
        await redis_client.aclose()

        # Stop circuit breaker metrics collector (Phase 3 ADR-015)
        if hasattr(app.state, "cb_collector_task"):
            try:
                app.state.cb_collector_task.cancel()
                await app.state.cb_collector_task
            except asyncio.CancelledError:
                pass  # Expected
            except Exception as exc:  # noqa: BLE001
                logger.warning("Error stopping circuit breaker collector: %s", exc)

        # Close checkpointer-owned resources (not the shared pool)
        bundle_redis = getattr(checkpointer_bundle, "redis_client", None)
        if bundle_redis is not None:
            try:
                await bundle_redis.aclose()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to close checkpointer redis client: %s", exc)

        if getattr(checkpointer_bundle, "owns_pg_pool", False):
            bundle_pool = getattr(checkpointer_bundle, "pg_pool", None)
            if bundle_pool is not None and not bundle_pool.is_closing():
                try:
                    await bundle_pool.close()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Failed to close checkpointer pg_pool: %s", exc)

        # Close the shared RAG/indexing pool
        from ..rag.pool import close_shared_pool

        await close_shared_pool()
        app.state.pg_pool = None

        # Close the shared RAG pipeline
        from ..rag.pipeline_singleton import close_shared_pipeline

        close_shared_pipeline()

    return app


# ── Checkpoint recovery on startup (B-5) ────────────────────────────────────

#: Wall-clock budget for the recovery pass. Matches
#: ``composite.RECOVERY_TIMEOUT_SECONDS``; a partial recovery is preferred over
#: blocking the service start indefinitely.
RECOVERY_TIMEOUT_SECONDS = 30.0


async def _run_checkpoint_recovery(bundle: Any) -> dict[str, int] | None:
    """Restore checkpoint state at startup, never failing the boot.

    Only the composite checkpointer implements ``recover()``; single-layer
    backends (``redis_only`` / ``postgres_only``) have no cross-layer delta to
    reconcile, so they start without one. A checkpointer that failed to build
    at all (``checkpointer is None``) is likewise a no-op.

    Exceptions from recovery are logged and swallowed: an unavailable
    PostgreSQL or Redis layer degrades the service to partial session history,
    which is recoverable, whereas refusing to start is not.
    """
    checkpointer = getattr(bundle, "checkpointer", None)
    recover = getattr(checkpointer, "recover", None)
    if recover is None:
        logger.info(
            "Checkpoint recovery skipped: backend has no recover() (backend=%s)",
            getattr(bundle, "backend", "none"),
        )
        return None

    try:
        stats = await recover(timeout_seconds=RECOVERY_TIMEOUT_SECONDS)
    except Exception:
        logger.exception("Checkpoint recovery failed; starting with whatever state is on disk")
        return None

    logger.info(
        "checkpoint_recovery_done pg_checkpoints_recovered=%d redis_delta_replayed=%d "
        "conflicts_resolved=%d corrupted_states=%d threads_skipped=%d",
        stats.get("pg_checkpoints_recovered", 0),
        stats.get("redis_delta_replayed", 0),
        stats.get("conflicts_resolved", 0),
        stats.get("corrupted_states", 0),
        stats.get("threads_skipped", 0),
    )
    if stats.get("threads_skipped"):
        logger.warning(
            "Checkpoint recovery incomplete: %d thread(s) not reached within %.0fs; "
            "they will recover from the PostgreSQL snapshot only",
            stats["threads_skipped"],
            RECOVERY_TIMEOUT_SECONDS,
        )
    return stats


# ── SSE stream generator (AG-3: full event protocol) ──────────────────────────


def _iter_stream_messages(chunk: Any) -> list[Any]:
    """Extract LangChain messages from a ``graph.astream`` chunk.

    Handles both node-keyed chunks (``{"planner": {"messages": [...]}}``) and
    flat chunks (``{"messages": [...]}``).
    """
    if not isinstance(chunk, dict):
        return []
    messages: list[Any] = []
    if "messages" in chunk:
        flat = chunk["messages"]
        if isinstance(flat, list):
            messages.extend(flat)
    for node_output in chunk.values():
        if isinstance(node_output, dict):
            node_messages = node_output.get("messages", [])
            if isinstance(node_messages, list):
                messages.extend(node_messages)
    return messages


def _artifact_payload(content: Any) -> dict[str, Any] | None:
    """Extract a file_export result from a ToolMessage content.

    ToolMessage content is a JSON-encoded string when produced by a LangChain
    tool. Returns the decoded dict when it carries an ``artifact_id``, else
    ``None`` so non-artifact tool results are ignored.
    """
    payload: Any = content
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            return None
    if isinstance(payload, dict) and payload.get("artifact_id"):
        return payload
    return None


# ── Tool result inspection (H-4) ──────────────────────────────────────────────
#
# Tool payloads are recognised by *shape*, never by tool name: web_search
# returns a list, rag_query a dict with ``chunks``, file_export a dict with
# ``artifact_id``, a failed call a dict with ``error``.


def _decode_tool_payload(content: Any) -> Any:
    """Decode a ToolMessage content into a Python payload.

    Accepts either the raw content (a JSON string, as produced by the
    tool_executor node) or an already-decoded payload; anything that is not
    JSON-decodable is returned unchanged.
    """
    if not isinstance(content, str):
        return content
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        return content


def _build_tool_result_preview(payload: Any) -> dict[str, Any]:
    """Build the short preview dict for the tool-call preview (G-1).

    * ``web_search`` (list) -> ``{snippet_count}``;
    * ``rag_query`` (dict with chunks) -> ``{chunk_count, top_score}`` — the
      chunks themselves travel in the separate ``retrieved_docs`` event;
    * ``file_export`` (dict with artifact_id) -> ``{artifact_id, format,
      filename}``;
    * failed call (dict with error) -> ``{error}``.

    Unrecognised shapes yield an empty preview rather than guessing.
    """
    payload = _decode_tool_payload(payload)
    if isinstance(payload, list):
        return {"snippet_count": len(payload)}
    if isinstance(payload, dict):
        if isinstance(payload.get("chunks"), list):
            return {
                "chunk_count": payload.get("chunk_count", len(payload["chunks"])),
                "top_score": payload.get("top_score", 0.0),
            }
        if payload.get("artifact_id"):
            return {
                "artifact_id": payload["artifact_id"],
                "format": payload.get("format"),
                "filename": payload.get("filename"),
            }
        if payload.get("error"):
            return {"error": str(payload["error"])}
    return {}


def _parse_tool_full_results(payload: Any) -> list[dict[str, Any]] | None:
    """Extract the full result list for the web search panel (G-3).

    Only a list payload carries full results (``web_search``). ``rag_query``
    returns ``None`` — its chunks arrive via ``retrieved_docs`` — and so does
    ``file_export``, whose artifact travels via ``artifact_ready``.
    """
    payload = _decode_tool_payload(payload)
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    return None


def _extract_chunks(payload: Any) -> list[Any] | None:
    """Return the ``chunks`` list of a rag_query payload, else ``None``.

    ``None`` distinguishes "not a rag_query result" from an empty retrieval,
    which is a legitimate result and still emits its event.
    """
    payload = _decode_tool_payload(payload)
    if isinstance(payload, dict) and isinstance(payload.get("chunks"), list):
        return payload["chunks"]
    return None


def _build_retrieved_docs_payload(chunks: list[Any], tool_call_id: str) -> dict[str, Any]:
    """Build the ``retrieved_docs`` payload for the citations panel (G-2)."""
    dicts = [c for c in chunks if isinstance(c, dict)]
    top_score = 0.0
    if dicts:
        try:
            top_score = float(dicts[0].get("score", 0.0))
        except (TypeError, ValueError):
            top_score = 0.0
    return {
        "tool_call_id": tool_call_id,
        "chunk_count": len(chunks),
        "top_score": top_score,
        "source_uris": [c["source_uri"] for c in dicts if c.get("source_uri")],
        "chunks": list(chunks),
    }


def _iter_retrieved_docs(chunk: Any) -> list[list[Any]]:
    """Extract retrieved-chunk lists from a ``graph.astream`` chunk.

    Mirrors ``_iter_stream_messages``: handles node-keyed chunks
    (``{"rag_retriever": {"retrieved_docs": [...]}}``) and flat ones
    (``{"retrieved_docs": [...]}``).
    """
    if not isinstance(chunk, dict):
        return []
    found: list[list[Any]] = []
    if isinstance(chunk.get("retrieved_docs"), list):
        found.append(chunk["retrieved_docs"])
    for node_output in chunk.values():
        if isinstance(node_output, dict) and isinstance(node_output.get("retrieved_docs"), list):
            found.append(node_output["retrieved_docs"])
    return found


def _matching_rag_call_id(rag_queries: dict[str, str], query: str) -> str | None:
    """Most recent ``rag_query`` tool_call_id that asked for *query*, if any.

    Only an id for the very same question is reusable for node-driven
    retrieval; reusing an unrelated call's id would overwrite that call's own
    preview with chunks from a different search.
    """
    wanted = normalise_query(query)
    if not wanted:
        return None
    for call_id, tool_query in reversed(list(rag_queries.items())):
        if normalise_query(tool_query) == wanted:
            return call_id
    return None


async def _stream_generator(session_id: str) -> Any:
    """Yield SSE chunks for *session_id* (AG-3 event protocol, ADR-007).

    Reads from the background graph task via an asyncio.Queue and emits, in
    order: ``metadata`` (once, for the user message), ``token`` x N,
    ``tool_call`` / ``tool_result`` / ``artifact_ready`` for the Phase 2 tool
    lifecycle (H-4), then exactly one terminal event — ``cancelled``, ``error``
    or ``done``. An RFC 8895 heartbeat comment line is emitted whenever the
    queue is idle.
    """
    session = _sessions.get(session_id)
    if session is None:
        yield format_sse_event(
            "error",
            {"message": "Session not found", "type": "SessionNotFound"},
        )
        return

    queue: asyncio.Queue[Any] = session["queue"]
    token = session["token"]
    message_id: str = session.get("message_id") or uuid4().hex
    metadata_sent = False

    # H-4 bookkeeping: tool_call_id → tool name (ToolMessage.name is preferred,
    # this covers tools that do not stamp it), and the rag_query queries already
    # streamed as retrieved_docs so the same question is never announced twice.
    user_message = str(session.get("message") or "")
    tool_names: dict[str, str] = {}
    rag_queries: dict[str, str] = {}
    emitted_rag_queries: set[str] = set()
    synthetic_rag_call_sent = False

    try:
        while True:
            try:
                chunk = await asyncio.wait_for(queue.get(), timeout=HEARTBEAT_INTERVAL_SECONDS)
            except TimeoutError:
                # Heartbeat to keep connection alive (RFC 8895 comment line)
                yield ": keepalive\n\n"
                continue

            if chunk is None:
                # Stream finished — determine terminal event
                if token.is_cancelled:
                    yield format_sse_event("cancelled", {"reason": token.reason})
                else:
                    yield format_sse_event("done", {})
                break

            # ── PII metadata chunk (AG-3, ADR-014) ───────────────────────────
            # Emitted exactly once per stream, for the user message only.
            if isinstance(chunk, dict) and CHUNK_KEY_METADATA in chunk:
                if not metadata_sent:
                    metadata_sent = True
                    detection = await chunk[CHUNK_KEY_METADATA]
                    yield format_sse_event(
                        "metadata", format_metadata_payload(message_id, detection)
                    )
                continue

            # Check for graph execution error
            if isinstance(chunk, dict) and CHUNK_KEY_ERROR in chunk:
                exc = chunk[CHUNK_KEY_ERROR]
                # No traceback in the payload — it goes to the log streams instead.
                yield format_sse_event(
                    "error",
                    {"message": str(exc), "type": type(exc).__name__},
                )
                break

            # Check for graph cancellation
            if isinstance(chunk, dict) and CHUNK_KEY_CANCELLED in chunk:
                cancelled_payload = chunk[CHUNK_KEY_CANCELLED]
                # cancelled preferred over error (consistent with F-1 requirement)
                yield format_sse_event("cancelled", cancelled_payload)
                break

            # ── Graph payload chunk ───────────────────────────────────────────
            for msg in _iter_stream_messages(chunk):
                if isinstance(msg, ToolMessage):
                    artifact = _artifact_payload(msg.content)
                    if artifact is not None:
                        yield format_sse_event("artifact_ready", artifact)

                    payload = _decode_tool_payload(msg.content)
                    call_id = str(getattr(msg, "tool_call_id", "") or "")
                    tool_name = getattr(msg, "name", None) or tool_names.get(call_id) or "unknown"
                    yield format_sse_event(
                        "tool_result",
                        {
                            "tool_call_id": call_id,
                            "tool_name": tool_name,
                            "preview": _build_tool_result_preview(payload),
                            "full_results": _parse_tool_full_results(payload),
                        },
                    )

                    rag_chunks = _extract_chunks(payload)
                    if rag_chunks is not None and call_id:
                        yield format_sse_event(
                            "retrieved_docs",
                            _build_retrieved_docs_payload(rag_chunks, call_id),
                        )
                        answered = normalise_query(rag_queries.get(call_id))
                        if answered:
                            emitted_rag_queries.add(answered)
                    continue

                content = msg.content if hasattr(msg, "content") else str(msg)
                if isinstance(content, list):
                    # Content blocks (LangChain v1): concatenate plain text parts.
                    content = "".join(
                        part.get("text", "")
                        for part in content
                        if isinstance(part, dict) and part.get("type") == "text"
                    )
                if content:
                    yield format_sse_event("token", {"token": content})

                for tool_call in getattr(msg, "tool_calls", None) or []:
                    call_id = tool_call.get("id")
                    if call_id is None:
                        continue
                    tool_name = tool_call.get("name") or "unknown"
                    args = tool_call.get("args") or {}
                    
                    # Validate required parameters for web_search tool
                    if tool_name == "web_search" and not args.get("query"):
                        logger.warning(
                            "web_search tool call missing required 'query' parameter for call_id %s",
                            call_id
                        )
                        args = {"query": "", "max_results": 5}  # Provide default empty query
                    
                    tool_names[str(call_id)] = tool_name
                    if tool_name == RAG_QUERY_TOOL:
                        rag_queries[str(call_id)] = str(args.get("query") or "")
                    yield format_sse_event(
                        "tool_call",
                        {
                            "tool_call_id": call_id,
                            "tool_name": tool_name,
                            "args": args,
                        },
                    )

            for docs in _iter_retrieved_docs(chunk):
                if not docs:
                    # An empty retrieval closes no preview — nothing to render.
                    continue
                query_key = normalise_query(user_message)
                if query_key and query_key in emitted_rag_queries:
                    logger.debug(
                        "retrieved_docs suppressed for session %s — the same query was "
                        "already streamed from the rag_query tool result",
                        session_id,
                    )
                    continue

                rag_call_id = _matching_rag_call_id(rag_queries, user_message)
                if rag_call_id is None:
                    # The rag_retriever node is not an LLM tool call, so a
                    # synthetic tool_call is emitted first: the UI registers the
                    # preview on tool_call and flips it to done on retrieved_docs.
                    rag_call_id = RAG_RETRIEVER_TOOL_CALL_ID
                    if not synthetic_rag_call_sent:
                        synthetic_rag_call_sent = True
                        yield format_sse_event(
                            "tool_call",
                            {
                                "tool_call_id": rag_call_id,
                                "tool_name": RAG_QUERY_TOOL,
                                "args": {"query": user_message},
                            },
                        )
                if query_key:
                    emitted_rag_queries.add(query_key)
                yield format_sse_event(
                    "retrieved_docs",
                    _build_retrieved_docs_payload(docs, rag_call_id),
                )

    finally:
        # Always unsubscribe to prevent Redis listener leak (C-4)
        session_sub = session.get("subscriber")
        if session_sub is not None:
            await session_sub.unsubscribe(session_id)


# ── Module-level app instance (built lazily) ──────────────────────────────────

app: FastAPI


def __getattr__(name: str) -> object:
    """Build the module-level ``app`` on first access (PEP 562).

    ``create_agent_app()`` reads the ``settings`` singleton, which validates
    fail-fast. Constructing it at import time would make ``import
    llm_client.agent.service`` (and therefore every test importing it) depend on
    a fully valid environment. The app is still built eagerly in practice:
    ``uvicorn llm_client.agent.service:app`` and ``python -m llm_client.agent``
    both resolve the attribute before the server starts.
    """
    if name == "app":
        global app
        app = create_agent_app()
        return app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
