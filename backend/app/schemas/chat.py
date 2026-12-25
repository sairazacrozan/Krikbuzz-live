from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.chat_message import ChatMessage

MAX_CHAT_MESSAGE_LENGTH = 500


class ChatMessageCreateRequest(BaseModel):
    """Request payload for posting a moderated fan chat message."""

    text: str = Field(description="Chat message content (1 to 500 characters after trimming)")

    @field_validator("text")
    @classmethod
    def validate_text(cls, value: str) -> str:
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("Chat message cannot be empty or whitespace-only.")
        if len(trimmed) > MAX_CHAT_MESSAGE_LENGTH:
            raise ValueError(
                f"Chat message cannot exceed {MAX_CHAT_MESSAGE_LENGTH} characters."
            )
        return trimmed


class ChatMessageResponse(BaseModel):
    """Public serialized chat message (never exposes email or private fields)."""

    id: int
    match_id: str
    user_id: int
    display_name: str
    text: str
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class ChatHistoryResponse(BaseModel):
    """Cursor-paginated chat history in chronological order."""

    match_id: str
    messages: list[ChatMessageResponse]
    limit: int
    has_more_older: bool
    oldest_id: int | None
    newest_id: int | None


class WebSocketChatMessagePayload(BaseModel):
    """Nested message object in WebSocket chat_message broadcasts."""

    id: int
    user_id: int
    display_name: str
    text: str
    created_at: datetime


class WebSocketChatMessageEvent(BaseModel):
    """WebSocket event broadcast after a moderated chat message commits."""

    type: Literal["chat_message"] = "chat_message"
    match_id: str
    message: WebSocketChatMessagePayload


def serialize_chat_message(msg: ChatMessage, display_name: str) -> ChatMessageResponse:
    return ChatMessageResponse(
        id=msg.id,
        match_id=msg.match_id,
        user_id=msg.user_id,
        display_name=display_name,
        text=msg.text,
        created_at=msg.created_at,
    )


def serialize_ws_chat_event(msg: ChatMessage, display_name: str) -> dict:
    return WebSocketChatMessageEvent(
        match_id=msg.match_id,
        message=WebSocketChatMessagePayload(
            id=msg.id,
            user_id=msg.user_id,
            display_name=display_name,
            text=msg.text,
            created_at=msg.created_at,
        ),
    ).model_dump(mode="json")
