"""Asking a chat model, whichever one it is (design, section 11).

The fake makes no network calls. OpenRouter is used only when the settings say so.
Callers get an answer that fits the schema, or a ChatError with a fixed code.
"""

from collections.abc import Callable, Mapping
from decimal import Decimal
from typing import Any, Protocol

from pydantic import BaseModel, ValidationError

from app.core.config import ChatProvider, Settings
from app.services.chat_errors import ChatError, ChatRefusedError, UnusableAnswerError, Usage
from app.services.chat_request import ChatReply, ChatRequest, estimate_tokens
from app.services.openrouter import OpenRouterChat
from app.services.spending import SpendingRecord

__all__ = [
    "ChatError",
    "ChatModel",
    "ChatRefusedError",
    "ChatReply",
    "ChatRequest",
    "FakeChat",
    "OpenRouterChat",
    "UnusableAnswerError",
    "Usage",
]

MAX_ANSWER_CHARACTERS = 50_000

Answers = Mapping[type[BaseModel], Callable[[dict[str, Any]], BaseModel]]


class ChatModel(Protocol):
    provider: str
    model: str

    def complete(self, request: ChatRequest, *, max_tokens: int, seconds: float) -> ChatReply: ...


class FakeChat:
    """Answers made by code from the data alone: the same input always gives the same answer.

    It shows that the workflow works, and says nothing about the quality of a real one.
    """

    provider = ChatProvider.FAKE.value
    model = "fixed-answers-1"

    def __init__(self, answers: Answers) -> None:
        self._answers = answers

    def complete(self, request: ChatRequest, *, max_tokens: int, seconds: float) -> ChatReply:
        content = self._answers[request.schema](request.data).model_dump_json()
        usage = Usage(request.estimated_tokens, estimate_tokens(content), Decimal(0))
        return ChatReply(content, usage)


def build_chat_model(settings: Settings, fake_answers: Answers) -> ChatModel | None:
    """None while drafts are off. Calls nothing yet."""
    if settings.chat_provider is ChatProvider.OFF:
        return None
    if settings.chat_provider is ChatProvider.FAKE:
        return FakeChat(fake_answers)
    return OpenRouterChat(
        settings.llm_api_key,
        model=settings.llm_model,
        input_price=settings.llm_input_price,
        output_price=settings.llm_output_price,
        spending=SpendingRecord.of(settings),
    )


def parse[T: BaseModel](schema: type[T], reply: ChatReply) -> T:
    """The answer, checked against the schema and its limits. Never repaired."""
    if not reply.content.strip():
        raise UnusableAnswerError("empty", reply.usage)
    if len(reply.content) > MAX_ANSWER_CHARACTERS:
        raise UnusableAnswerError("too_long", reply.usage)
    try:
        return schema.model_validate_json(reply.content)
    except ValidationError:
        # Without the cause: its text quotes the answer.
        raise UnusableAnswerError("wrong_schema", reply.usage) from None
