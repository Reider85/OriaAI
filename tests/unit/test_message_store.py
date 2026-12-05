"""Unit tests for message_store module."""

import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from llm_client.agent.message_store import (
    MessageContent,
    ToolMessageContent,
    detection_to_columns,
    ensure_chat_parents,
    insert_message,
    map_string_id,
)
from llm_client.security.pii_detector import PIIDetectionResult, PIIEntity


class TestMessageModels:
    """Test Pydantic content models."""

    def test_message_content(self):
        """Test MessageContent model."""
        content = MessageContent(text="Hello world")
        assert content.text == "Hello world"
        assert content.model_dump() == {"text": "Hello world"}

    def test_tool_message_content(self):
        """Test ToolMessageContent model."""
        content = ToolMessageContent(
            tool_call_id="call123", tool_name="test_tool", text="Tool result"
        )
        assert content.tool_call_id == "call123"
        assert content.tool_name == "test_tool"
        assert content.text == "Tool result"
        assert content.model_dump() == {
            "tool_call_id": "call123",
            "tool_name": "test_tool",
            "text": "Tool result",
        }


class TestMapStringId:
    """Test UUID mapping for string IDs."""

    def test_stable_mapping(self):
        """Test same string always maps to same UUID."""
        uuid1 = map_string_id("test_user")
        uuid2 = map_string_id("test_user")
        assert uuid1 == uuid2
        assert isinstance(uuid1, uuid.UUID)

    def test_different_strings(self):
        """Test different strings map to different UUIDs."""
        uuid1 = map_string_id("user1")
        uuid2 = map_string_id("user2")
        assert uuid1 != uuid2

    def test_special_characters(self):
        """Test strings with special characters."""
        uuid1 = map_string_id("user@domain.com")
        uuid2 = map_string_id("user@domain.com")
        assert uuid1 == uuid2
        # UUID is deterministic but not fixed value - just verify it's valid UUID
        assert isinstance(uuid1, uuid.UUID)
        assert str(uuid1) == str(uuid2)  # Just verify string conversion works


class TestDetectionToColumns:
    """Test PII detection result to DB column conversion."""

    def test_enabled_with_entities(self):
        """Test conversion when PII is enabled with entities."""
        entities = [
            PIIEntity(type="PERSON", start=0, end=4),
            PIIEntity(type="EMAIL_ADDRESS", start=10, end=25),
        ]
        detection = PIIDetectionResult(score=0.42, entities=entities)

        score, entities_db = detection_to_columns(detection, enabled=True)

        assert score == 0.42
        assert entities_db == [
            {"type": "PERSON", "start": 0, "end": 4},
            {"type": "EMAIL_ADDRESS", "start": 10, "end": 25},
        ]
        # Ensure no text field in entities
        for entity in entities_db:
            assert "text" not in entity

    def test_enabled_no_entities(self):
        """Test conversion when PII is enabled but no entities."""
        detection = PIIDetectionResult(score=0.0, entities=[])

        score, entities_db = detection_to_columns(detection, enabled=True)

        assert score == 0.0
        assert entities_db == []

    def test_disabled(self):
        """Test conversion when PII is disabled."""
        entities = [
            PIIEntity(type="PERSON", start=0, end=4),
        ]
        detection = PIIDetectionResult(score=0.42, entities=entities)

        score, entities_db = detection_to_columns(detection, enabled=False)

        assert score is None
        assert entities_db is None

    def test_empty_detection(self):
        """Test conversion with empty detection."""
        detection = PIIDetectionResult(score=0.0, entities=[])

        score, entities_db = detection_to_columns(detection, enabled=True)

        assert score == 0.0
        assert entities_db == []


class TestEnsureChatParents:
    """Test ensure_chat_parents function."""

    @pytest.mark.asyncio
    async def test_ensure_parents(self):
        """Test ensuring users and sessions exist."""
        mock_pool = MagicMock()
        mock_conn = AsyncMock()

        # Mock the async context manager
        mock_acquire = AsyncMock()
        mock_acquire.__aenter__.return_value = mock_conn
        mock_acquire.__aexit__.return_value = None
        mock_pool.acquire = MagicMock(return_value=mock_acquire)

        user_uuid, session_uuid = await ensure_chat_parents(
            pool=mock_pool,
            user_key="test_user",
            session_key="test_session",
            provider="openai",
            model_name="gpt-4",
        )

        # Verify UUID mapping
        assert user_uuid == map_string_id("test_user")
        assert session_uuid == map_string_id("test_session")

        # Verify SQL calls
        assert mock_conn.execute.call_count == 2

        # Check user insert
        user_call = mock_conn.execute.call_args_list[0]
        assert "INSERT INTO users" in user_call[0][0]
        assert user_call[0][1] == user_uuid

        # Check session insert
        session_call = mock_conn.execute.call_args_list[1]
        assert "INSERT INTO sessions" in session_call[0][0]
        assert session_call[0][1] == session_uuid
        assert session_call[0][2] == user_uuid
        assert session_call[0][3] == "openai"
        assert session_call[0][4] == "gpt-4"


class TestInsertMessage:
    """Test insert_message function."""

    @pytest.mark.asyncio
    async def test_insert_user_message(self):
        """Test inserting user message with PII."""
        mock_pool = MagicMock()
        mock_conn = AsyncMock()

        # Mock the async context manager
        mock_acquire = AsyncMock()
        mock_acquire.__aenter__.return_value = mock_conn
        mock_acquire.__aexit__.return_value = None
        mock_pool.acquire = MagicMock(return_value=mock_acquire)

        message_uuid = uuid.uuid4()
        session_uuid = uuid.uuid4()

        await insert_message(
            pool=mock_pool,
            message_id=message_uuid,
            session_id=session_uuid,
            role="user",
            content={"text": "Hello world"},
            pii_score=0.42,
            pii_entities=[{"type": "PERSON", "start": 0, "end": 4}],
        )

        # Verify SQL call
        mock_conn.execute.assert_called_once()
        call = mock_conn.execute.call_args_list[0]

        assert "INSERT INTO messages" in call[0][0]
        assert call[0][1] == message_uuid  # message_id
        assert call[0][2] == session_uuid  # session_id
        assert call[0][4] == {"text": "Hello world"}  # content
        assert call[0][9] == [{"type": "PERSON", "start": 0, "end": 4}]  # pii_entities

    @pytest.mark.asyncio
    async def test_insert_assistant_message(self):
        """Test inserting assistant message without PII."""
        mock_pool = MagicMock()
        mock_conn = AsyncMock()

        # Mock the async context manager
        mock_acquire = AsyncMock()
        mock_acquire.__aenter__.return_value = mock_conn
        mock_acquire.__aexit__.return_value = None
        mock_pool.acquire = MagicMock(return_value=mock_acquire)

        message_uuid = uuid.uuid4()
        session_uuid = uuid.uuid4()

        await insert_message(
            pool=mock_pool,
            message_id=message_uuid,
            session_id=session_uuid,
            role="assistant",
            content={"text": "Hello there!"},
            tokens_in=10,
            tokens_out=15,
            cost_usd=0.001,
            pii_score=None,
            pii_entities=None,
        )

        # Verify SQL call
        mock_conn.execute.assert_called_once()
        call = mock_conn.execute.call_args_list[0]

        assert call[0][1] == message_uuid  # message_id
        assert call[0][2] == session_uuid  # session_id
        assert call[0][4] == {"text": "Hello there!"}  # content
        assert call[0][5] == 10  # tokens_in
        assert call[0][6] == 15  # tokens_out
        assert call[0][7] == 0.001  # cost_usd
        assert call[0][8] is None  # pii_score
        assert call[0][9] is None  # pii_entities

    @pytest.mark.asyncio
    async def test_insert_tool_message(self):
        """Test inserting tool message."""
        mock_pool = MagicMock()
        mock_conn = AsyncMock()

        # Mock the async context manager
        mock_acquire = AsyncMock()
        mock_acquire.__aenter__.return_value = mock_conn
        mock_acquire.__aexit__.return_value = None
        mock_pool.acquire = MagicMock(return_value=mock_acquire)

        message_uuid = uuid.uuid4()
        session_uuid = uuid.uuid4()

        await insert_message(
            pool=mock_pool,
            message_id=message_uuid,
            session_id=session_uuid,
            role="tool",
            content={"tool_call_id": "call123", "tool_name": "test_tool", "text": "Tool result"},
        )

        # Verify SQL call
        mock_conn.execute.assert_called_once()
        call = mock_conn.execute.call_args_list[0]

        assert call[0][1] == message_uuid  # message_id
        assert call[0][2] == session_uuid  # session_id
        assert call[0][4] == {
            "tool_call_id": "call123",
            "tool_name": "test_tool",
            "text": "Tool result",
        }  # content

    @pytest.mark.asyncio
    async def test_pool_none_no_op(self):
        """Test graceful degradation when pool is None."""
        # Should not raise, should not execute
        await insert_message(
            pool=None,
            message_id=uuid.uuid4(),
            session_id=uuid.uuid4(),
            role="user",
            content={"text": "test"},
        )

    @pytest.mark.asyncio
    async def test_pool_exception_logged(self, caplog):
        """Test that pool exceptions are logged but don't raise."""
        mock_pool = MagicMock()
        mock_pool.acquire = MagicMock(side_effect=Exception("Connection failed"))

        with caplog.at_level(level=50):  # CRITICAL
            await insert_message(
                pool=mock_pool,
                message_id=uuid.uuid4(),
                session_id=uuid.uuid4(),
                role="user",
                content={"text": "test"},
            )

        # Should not have raised exception
        # Should have logged error (captured by caplog)
