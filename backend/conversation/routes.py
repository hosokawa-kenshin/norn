from typing import Any

from fastapi import APIRouter, Query

from backend.conversation import history
from backend.conversation import chat as chat_service
from backend.conversation.chat import ChatRequest


router = APIRouter()


@router.post('/api/unified-conversation/open')
def open_unified_conversation() -> dict[str, Any]:
    return history.open_unified_conversation()


@router.get('/api/unified-conversation/messages')
def list_unified_messages(
    before: int | None = Query(default=None, ge=1),
    limit: int = Query(default=100, ge=1, le=200),
) -> dict[str, Any]:
    return history.unified_messages_page(before, limit)


@router.get('/api/conversations')
def list_conversations() -> list[dict[str, str]]:
    return history.query_conversations()


@router.get('/api/conversations/{conversation_id}/messages')
def list_messages(conversation_id: str) -> list[dict[str, str]]:
    return history.query_conversation_history(conversation_id)


@router.post('/api/chat')
async def chat(request: ChatRequest) -> dict[str, Any]:
    return await chat_service.chat(request)
