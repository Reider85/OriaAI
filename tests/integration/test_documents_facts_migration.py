"""Integration tests for documents_facts migration (Phase 3 A-3)."""

import asyncio
import json
import uuid
from pathlib import Path

import asyncpg
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import selectinload

from llm_client.rag.indexing.models import Base, Document, DocumentFact


@pytest.fixture
def alembic_config(database_url):
    """Alembic config for testing migrations."""
    # Path to alembic.ini
    alembic_ini_path = Path(__file__).parent.parent.parent / "alembic.ini"

    # Create alembic config
    config = Config(alembic_ini_path)
    config.set_main_option(
        "sqlalchemy.url", database_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    )

    return config


@pytest.fixture
async def async_engine(database_url):
    """Async SQLAlchemy engine for ORM tests."""
    url = database_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    engine = create_async_engine(url)
    yield engine
    await engine.dispose()


def _current_revision(database_url: str) -> str | None:
    async def read() -> str | None:
        url = database_url.replace("postgresql+asyncpg://", "postgresql://")
        conn = await asyncpg.connect(url)
        try:
            return await conn.fetchval("SELECT version_num FROM alembic_version")
        finally:
            await conn.close()

    return asyncio.run(read())


@pytest.mark.integration
class TestDocumentsFactsMigration:
    """Integration tests for documents_facts migration."""

    @pytest.mark.asyncio
    async def test_pgvector_extension_active(self, database_url):
        """Test pgvector extension is active."""
        import asyncpg

        pool = await asyncpg.create_pool(database_url, min_size=1, max_size=2)
        async with pool.acquire() as conn:
            result = await conn.fetchrow("SELECT extname FROM pg_extension WHERE extname='vector'")
            assert result is not None, "pgvector extension not found"
        await pool.close()

    @pytest.mark.asyncio
    async def test_migration_upgrade_creates_table(self, database_url):
        """Test upgrade creates documents_facts table with correct schema."""
        import asyncpg

        # Test that table exists after upgrade
        pool = await asyncpg.create_pool(database_url, min_size=1, max_size=2)
        async with pool.acquire() as conn:
            # Check table exists
            result = await conn.fetchrow(
                """
                SELECT table_name 
                FROM information_schema.tables 
                WHERE table_name = 'documents_facts'
                """
            )
            assert result is not None, "documents_facts table not found"

            # Check columns exist
            columns = await conn.fetch(
                """
                SELECT column_name, data_type, is_nullable, column_default
                FROM information_schema.columns
                WHERE table_name = 'documents_facts'
                ORDER BY ordinal_position
                """
            )
            column_names = [row["column_name"] for row in columns]
            expected_columns = [
                "id",
                "document_id",
                "fact_text",
                "fact_embedding",
                "fact_metadata",
                "extracted_at",
                "extractor_model",
            ]
            for col in expected_columns:
                assert col in column_names, f"Column {col} missing"

            # Check indexes exist
            indexes = await conn.fetch(
                """
                SELECT indexname
                FROM pg_indexes
                WHERE tablename = 'documents_facts'
                """
            )
            index_names = [row["indexname"] for row in indexes]
            expected_indexes = [
                "ix_documents_facts_document_id",
                "ix_documents_facts_extracted_at",
                "ix_documents_facts_embedding_hnsw",
                "ix_documents_facts_text_search",
            ]
            for idx in expected_indexes:
                assert idx in index_names, f"Index {idx} missing"

            # Check fact_embedding is vector type (not float[])
            result = await conn.fetchrow(
                """
                SELECT atttypid::regtype as vector_type
                FROM pg_attribute
                WHERE attrelid = 'documents_facts'::regclass
                AND attname = 'fact_embedding'
                """
            )
            assert result is not None, "fact_embedding column not found"
            assert result["vector_type"] == "vector", (
                f"fact_embedding should be vector type, got {result['vector_type']}"
            )

        await pool.close()

    @pytest.mark.asyncio
    async def test_hnsw_index_exists(self, database_url):
        """Test HNSW index on fact_embedding exists."""
        import asyncpg

        pool = await asyncpg.create_pool(database_url, min_size=1, max_size=2)
        async with pool.acquire() as conn:
            result = await conn.fetchrow(
                """
                SELECT indexname, indexdef
                FROM pg_indexes
                WHERE tablename = 'documents_facts' 
                AND indexname = 'ix_documents_facts_embedding_hnsw'
                """
            )
            assert result is not None, "HNSW index ix_documents_facts_embedding_hnsw not found"
            assert "hnsw" in result["indexdef"], "HNSW index not using hnsw method"
            assert "vector_cosine_ops" in result["indexdef"], (
                "HNSW index not using vector_cosine_ops"
            )
        await pool.close()

    def test_alembic_upgrade_downgrade(self, alembic_config, database_url):
        """Test alembic upgrade and downgrade operations."""
        # Test upgrade to head
        command.upgrade(alembic_config, "head")

        # Test current revision
        current = _current_revision(database_url)
        assert current == "009", f"Current revision should be 009, got {current}"

        # Test downgrade to 008
        command.downgrade(alembic_config, "008")

        # Test current revision after downgrade
        current = _current_revision(database_url)
        assert current == "008", f"Current revision should be 008 after downgrade, got {current}"

        # Test upgrade back to head
        command.upgrade(alembic_config, "head")

        # Final check
        current = _current_revision(database_url)
        assert current == "009", f"Current revision should be 009 after re-upgrade, got {current}"

    @pytest.mark.asyncio
    async def test_foreign_key_cascade(self, database_url):
        """Test foreign key CASCADE deletion."""
        import asyncpg

        pool = await asyncpg.create_pool(database_url, min_size=1, max_size=2)
        async with pool.acquire() as conn:
            # Create a document
            doc_id = str(uuid.uuid4())
            user_id = str(uuid.uuid4())
            await conn.execute("INSERT INTO users (id) VALUES ($1)", user_id)
            await conn.execute(
                """
                INSERT INTO documents (id, user_id, source_type, content_hash, content)
                VALUES ($1, $2, 'test', $3, 'content')
                """,
                doc_id,
                user_id,
                f"hash-{doc_id}",
            )

            # Create a fact for this document
            fact_id = str(uuid.uuid4())
            await conn.execute(
                """
                INSERT INTO documents_facts (id, document_id, fact_text, fact_metadata)
                VALUES ($1, $2, 'test fact', '{}')
                """,
                fact_id,
                doc_id,
            )

            # Verify fact exists
            result = await conn.fetchrow(
                "SELECT id FROM documents_facts WHERE document_id = $1", doc_id
            )
            assert result is not None, "Fact not created"

            # Delete document
            await conn.execute("DELETE FROM documents WHERE id = $1", doc_id)

            # Verify fact is deleted (CASCADE)
            result = await conn.fetchrow(
                "SELECT id FROM documents_facts WHERE document_id = $1", doc_id
            )
            assert result is None, "Fact not deleted by CASCADE"

            # Clean up user
            await conn.execute("DELETE FROM users WHERE id = $1", user_id)

        await pool.close()

    @pytest.mark.asyncio
    async def test_orm_roundtrip_with_session(self, async_engine):
        """Test ORM model roundtrip: insert via ORM, read via ORM."""
        user_id = str(uuid.uuid4())
        doc_id = str(uuid.uuid4())
        async with async_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text("INSERT INTO users (id) VALUES (:id)"), {"id": user_id})
            await conn.execute(
                text("""
                    INSERT INTO documents (id, user_id, source_type, content_hash, content, metadata)
                    VALUES (CAST(:id AS uuid), CAST(:user_id AS uuid), 'test', :hash, :content, :meta)
                """),
                {
                    "id": doc_id,
                    "user_id": user_id,
                    "hash": f"hash-{doc_id}",
                    "content": "Test document content",
                    "meta": json.dumps({"title": "Test Document"}),
                },
            )

        Session = async_sessionmaker(async_engine, expire_on_commit=False)
        async with Session() as session:
            doc = await session.get(Document, uuid.UUID(doc_id))

            fact = DocumentFact(
                document_id=doc.id,
                fact_text="This is a test fact extracted from the document.",
                fact_metadata={"source": "test", "confidence": 0.95},
                extractor_model="gpt-4o-mini",
            )
            session.add(fact)
            await session.commit()
            await session.refresh(fact)

            fact.fact_embedding = [0.1] * 1536
            await session.commit()

            retrieved_fact = await session.get(
                DocumentFact, fact.id, options=[selectinload(DocumentFact.document)]
            )

            assert retrieved_fact is not None
            assert retrieved_fact.fact_text == fact.fact_text
            assert retrieved_fact.fact_metadata == {"source": "test", "confidence": 0.95}
            assert retrieved_fact.extractor_model == "gpt-4o-mini"
            assert retrieved_fact.extracted_at is not None

            assert retrieved_fact.fact_embedding is not None
            assert len(retrieved_fact.fact_embedding) == 1536
            assert retrieved_fact.fact_embedding[0] == 0.1

            assert retrieved_fact.document.id == doc.id
            assert retrieved_fact.document.meta == {"title": "Test Document"}

            await session.delete(doc)
            await session.commit()
            assert await session.get(DocumentFact, fact.id) is None, "Fact should be cascade-deleted"

        async with async_engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM documents WHERE id = :id"), {"id": doc_id}
            )
            await conn.execute(text("DELETE FROM users WHERE id = :id"), {"id": user_id})

    @pytest.mark.asyncio
    async def test_orm_fact_embedding_vector_type(self, async_engine):
        """Test that fact_embedding is properly stored as vector type."""
        user_id = str(uuid.uuid4())
        doc_id = str(uuid.uuid4())
        async with async_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text("INSERT INTO users (id) VALUES (:id)"), {"id": user_id})
            await conn.execute(
                text("""
                    INSERT INTO documents (id, user_id, source_type, content_hash, content)
                    VALUES (CAST(:id AS uuid), CAST(:user_id AS uuid), 'test', :hash, :content)
                """),
                {
                    "id": doc_id,
                    "user_id": user_id,
                    "hash": f"hash-{doc_id}",
                    "content": "Test content",
                },
            )

        Session = async_sessionmaker(async_engine, expire_on_commit=False)
        async with Session() as session:
            doc = await session.get(Document, uuid.UUID(doc_id))

            fact = DocumentFact(
                document_id=doc.id,
                fact_text="Test fact",
                fact_metadata={"test": True},
                extractor_model="gpt-4o-mini",
                fact_embedding=[0.5] * 1536,
            )
            session.add(fact)
            await session.commit()
            await session.refresh(fact)

            assert fact.fact_embedding is not None
            assert len(fact.fact_embedding) == 1536

        async with async_engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM documents WHERE id = :id"), {"id": doc_id}
            )
            await conn.execute(text("DELETE FROM users WHERE id = :id"), {"id": user_id})

    @pytest.mark.asyncio
    async def test_migration_downgrade_and_reupgrade(self, alembic_config, database_url):
        """Test downgrade then reupgrade preserves head state."""
        import asyncpg

        pool = await asyncpg.create_pool(database_url, min_size=1, max_size=2)
        async with pool.acquire() as conn:
            # Create a document and fact before downgrade
            doc_id = str(uuid.uuid4())
            user_id = str(uuid.uuid4())
            await conn.execute("INSERT INTO users (id) VALUES ($1)", user_id)
            await conn.execute(
                """
                INSERT INTO documents (id, user_id, source_type, content_hash, content)
                VALUES ($1, $2, 'test', $3, 'content')
                """,
                doc_id,
                user_id,
                f"hash-{doc_id}",
            )

            fact_id = str(uuid.uuid4())
            await conn.execute(
                """
                INSERT INTO documents_facts (id, document_id, fact_text)
                VALUES ($1, $2, 'test fact')
                """,
                fact_id,
                doc_id,
            )

            # Use alembic to downgrade (not raw SQL)
            await asyncio.to_thread(command.downgrade, alembic_config, "008")

            # Verify table is gone
            result = await conn.fetchrow(
                "SELECT table_name FROM information_schema.tables WHERE table_name = 'documents_facts'"
            )
            assert result is None, "documents_facts table still exists after downgrade"

            # Use alembic to reupgrade
            await asyncio.to_thread(command.upgrade, alembic_config, "head")

            # Verify table and indexes are back
            result = await conn.fetchrow(
                "SELECT table_name FROM information_schema.tables WHERE table_name = 'documents_facts'"
            )
            assert result is not None, "documents_facts table not recreated"

            # Verify HNSW index is back and working
            hnsw_result = await conn.fetchrow(
                """
                SELECT indexname, indexdef
                FROM pg_indexes
                WHERE tablename = 'documents_facts' 
                AND indexname = 'ix_documents_facts_embedding_hnsw'
                """
            )
            assert hnsw_result is not None, "HNSW index not recreated"
            assert "hnsw" in hnsw_result["indexdef"], "HNSW index not using hnsw method"
            assert "vector_cosine_ops" in hnsw_result["indexdef"], (
                "HNSW index not using vector_cosine_ops"
            )

            # Clean up
            await conn.execute("DELETE FROM documents WHERE id = $1", doc_id)
            await conn.execute("DELETE FROM users WHERE id = $1", user_id)

        await pool.close()
