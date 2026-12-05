"""VectorStoreFactory — pluggable vector store creation (ADR-003).

Phase 2: write-capable stores (chroma default, pgvector optional) plus a
read-only retriever path. Embeddings are constructed from Settings.
"""

import logging
import os
from typing import Any

from pydantic import SecretStr

from llm_client.config import Settings

logger = logging.getLogger(__name__)


def _config_get(config: Any, key: str, default: Any = None) -> Any:
    """Read *key* from a dict config or an object attribute."""
    if config is None:
        return default
    if isinstance(config, dict):
        return config.get(key, default)
    return getattr(config, key, default)


def create_embedding_function(settings: Settings | None = None) -> Any | None:
    """Build an embeddings instance for vector indexing/retrieval.

    Returns None when the provider is "none" — explicit disable.
    Falls back to local embeddings when cloud providers have no API keys available.
    """
    if settings is None:
        from llm_client.config import settings as default_settings

        settings = default_settings

    provider = (settings.embedding_provider or "none").lower()

    # Explicit disable
    if provider == "none":
        logger.info("EMBEDDING_PROVIDER=none — embeddings disabled")
        return None

    # Local embeddings provider
    elif provider == "local":
        logger.info("EMBEDDING_PROVIDER=local — using local embeddings")
        try:
            from llm_client.rag.retrieval.local_embeddings import LocalSentenceTransformerEmbeddings

            return LocalSentenceTransformerEmbeddings(
                model_name=settings.local_embedding_model,
                model_dir=settings.local_embedding_model_dir,
                device=settings.local_embedding_device,
            )
        except ImportError:
            logger.warning("sentence-transformers not available — local embeddings disabled")
            return None

    # Cloud providers with fallback to local
    elif provider in {"openai", "custom-openai", "zai"}:
        # Check if cloud provider credentials are available
        cloud_available = False
        api_key = None
        base_url = None
        orya_proxy_url = None
        orya_proxy_key = None

        if provider == "openai":
            cloud_available = bool(settings.openai_api_key)
            api_key = settings.openai_api_key
            base_url = None
        elif provider == "custom-openai":
            cloud_available = bool(settings.custom_openai_api_key) and bool(
                settings.custom_openai_base_url
            )
            api_key = settings.custom_openai_api_key
            base_url = settings.custom_openai_base_url
        elif provider == "zai":
            cloud_available = bool(settings.zai_api_key)
            api_key = settings.zai_api_key
            base_url = settings.zai_base_url
            orya_proxy_url = settings.orya_proxy_url if settings.orya_proxy_url else None
            orya_proxy_key = settings.orya_proxy_key if settings.orya_proxy_key else None

        if cloud_available:
            logger.info(f"EMBEDDING_PROVIDER={provider} — using cloud embeddings")
        else:
            logger.warning(
                f"EMBEDDING_PROVIDER={provider} API keys missing — falling back to local embeddings"
            )
            try:
                from llm_client.rag.retrieval.local_embeddings import (
                    LocalSentenceTransformerEmbeddings,
                )

                return LocalSentenceTransformerEmbeddings(
                    model_name=settings.local_embedding_model,
                    model_dir=settings.local_embedding_model_dir,
                    device=settings.local_embedding_device,
                )
            except ImportError:
                logger.warning("sentence-transformers not available — embeddings disabled")
                return None

        # Build cloud embeddings
        try:
            from langchain_openai import OpenAIEmbeddings

            # Use provider-specific model if available, otherwise fallback to embedding_model
            if provider == "custom-openai":
                model = settings.custom_openai_model
            elif provider == "zai":
                model = settings.embedding_model  # ZAI uses embedding_model for embeddings
            else:
                model = settings.embedding_model

            if orya_proxy_url:
                # Use OryaSecurity as reverse proxy for embeddings
                logger.info(f"Using OryaSecurity proxy for embeddings: {orya_proxy_url}")
                return OpenAIEmbeddings(
                    model=model,
                    api_key=SecretStr(orya_proxy_key) if orya_proxy_key else None,
                    base_url=orya_proxy_url,
                )
            else:
                # Direct connection to provider
                return OpenAIEmbeddings(
                    model=model,
                    api_key=SecretStr(api_key or "") if api_key else None,
                    base_url=base_url,
                )
        except ImportError:
            logger.warning("langchain-openai not installed — embeddings disabled")
            return None

    else:
        logger.info("EMBEDDING_PROVIDER=%s — embeddings disabled", provider)
        return None


def create_vector_store(
    config: Any = None,
    *,
    embedding_function: Any = None,
    settings: Settings | None = None,
) -> Any | None:
    """Create a write-capable vector store (raw LangChain store object).

    Returns None when VECTOR_STORE_KIND=none, the backend is unknown, or the
    backend package is not installed.
    """
    if settings is None:
        from llm_client.config import settings as default_settings

        settings = default_settings

    vector_store_kind = (
        _config_get(config, "vector_store_kind", None) or settings.vector_store_kind or "none"
    ).lower()
    env_kind = os.getenv("VECTOR_STORE_KIND")
    if env_kind:
        vector_store_kind = env_kind.lower()

    if vector_store_kind == "none":
        logger.info("VECTOR_STORE_KIND=none — vector store disabled")
        return None

    if embedding_function is None:
        embedding_function = create_embedding_function(settings)

    if vector_store_kind == "chroma":
        return _create_chroma_store(config, embedding_function, settings)
    if vector_store_kind == "pgvector":
        return _create_pgvector_store(config, embedding_function, settings)

    logger.warning("Unknown VECTOR_STORE_KIND=%r — falling back to none", vector_store_kind)
    return None


def create_vector_retriever(
    config: Any = None,
    *,
    embedding_function: Any = None,
    settings: Settings | None = None,
) -> Any | None:
    """Create a LangChain-compatible vector retriever (read path)."""
    store = create_vector_store(
        config,
        embedding_function=embedding_function,
        settings=settings,
    )
    if store is None:
        return None

    search_type = _config_get(config, "vector_search_type", "mmr")
    top_k = _config_get(config, "vector_top_k", 20)
    fetch_k = _config_get(config, "vector_fetch_k", 40)
    lambda_mult = _config_get(config, "vector_lambda_mult", 0.5)

    try:
        if search_type == "mmr":
            return store.as_retriever(
                search_type="mmr",
                k=top_k,
                fetch_k=fetch_k,
                lambda_mult=lambda_mult,
            )
        return store.as_retriever(search_type="similarity", k=top_k)
    except Exception as exc:  # noqa: BLE001 — factory must not crash the pipeline
        logger.warning("Failed to build vector retriever from store: %s", exc)
        return None


def _create_chroma_store(
    config: Any,
    embedding_function: Any,
    settings: Settings,
) -> Any | None:
    try:
        import chromadb
        from langchain_chroma import Chroma
    except ImportError:
        logger.warning("chromadb/langchain-chroma not installed — pip install 'llm-client[vector]'")
        return None

    chroma_dir = _config_get(config, "chroma_dir", None) or settings.chroma_persist_dir
    client = chromadb.PersistentClient(path=chroma_dir)
    client.get_or_create_collection("documents")
    return Chroma(
        client=client,
        collection_name="documents",
        embedding_function=embedding_function,
    )


def _create_pgvector_store(
    config: Any,
    embedding_function: Any,
    settings: Settings,
) -> Any | None:
    try:
        from langchain_postgres import PGVector
    except ImportError:
        try:
            from langchain_community.vectorstores import PGVector
        except ImportError:
            logger.warning(
                "langchain-postgres/langchain-community not installed — "
                "pip install 'llm-client[vector]'"
            )
            return None

    database_url = _config_get(config, "database_url", None) or settings.database_url
    return PGVector(
        connection=database_url,
        embedding_function=embedding_function,
        collection_name="documents",
    )


def get_vector_writer(settings: Settings | None = None) -> Any | None:
    """Build an async callable that indexes a Document into the vector store.

    Returns None when no vector store/embeddings are configured — callers
    treat that as "vector leg disabled".
    """
    if settings is None:
        from llm_client.config import settings as default_settings

        settings = default_settings

    store = create_vector_store(settings=settings)
    if store is None:
        return None

    try:
        from langchain_text_splitters import RecursiveCharacterTextSplitter
    except ImportError:
        try:
            from langchain.text_splitter import RecursiveCharacterTextSplitter as TextSplitter
        except ImportError:
            logger.warning("langchain text splitter not available — vector writer disabled")
            return None
        else:
            splitter = TextSplitter(chunk_size=1000, chunk_overlap=200)
    else:
        splitter = RecursiveCharacterTextSplitter(chunk_size=1000, chunk_overlap=200)

    async def _index_document(document: Any) -> None:
        chunks = splitter.split_text(document.content)
        if not chunks:
            return
        metadatas = [
            {
                "document_id": document.id,
                "user_id": document.user_id,
                "chunk_index": i,
                "source_uri": document.source_uri,
                "source_type": document.source_type,
            }
            for i in range(len(chunks))
        ]
        ids = [f"{document.id}:{i}" for i in range(len(chunks))]
        if hasattr(store, "aadd_texts"):
            await store.aadd_texts(chunks, metadatas=metadatas, ids=ids)
        else:
            store.add_texts(chunks, metadatas=metadatas, ids=ids)

    return _index_document


def get_vector_deleter(settings: Settings | None = None) -> Any | None:
    """Build an async callable that deletes all vector chunks for a document.

    Returns None when no vector store is configured — callers
    treat that as "vector leg disabled".
    """
    if settings is None:
        from llm_client.config import settings as default_settings

        settings = default_settings

    store = create_vector_store(settings=settings)
    if store is None:
        return None

    async def _delete_document_chunks(document_id: str) -> None:
        """Delete all vector chunks for a document by document_id metadata."""
        if hasattr(store, "adelete"):
            try:
                await store.adelete(where={"document_id": document_id})
                logger.info("Deleted vector chunks for document %s", document_id)
            except Exception as e:  # noqa: BLE001
                logger.warning("Failed to delete vector chunks for %s: %s", document_id, e)
        else:
            # Fallback: if store doesn't support adelete, log warning
            logger.warning(
                "Vector store %s does not support adelete — skipping cleanup", type(store).__name__
            )

    return _delete_document_chunks
