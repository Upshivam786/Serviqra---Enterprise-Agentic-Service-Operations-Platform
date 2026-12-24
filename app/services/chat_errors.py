"""What can go wrong with a chat model. Fixed codes: never anything a model or provider wrote."""

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class Usage:
    """As far as the provider said so. An unknown cost is None, never 0."""

    input_tokens: int | None = None
    output_tokens: int | None = None
    cost: Decimal | None = None  # in US dollars


class ChatError(Exception):
    """The model gave no answer. `is_temporary` tells whether to try again later."""

    def __init__(self, code: str, *, is_temporary: bool = True, usage: Usage | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.is_temporary = is_temporary
        self.usage = usage or Usage()


class ChatRefusedError(ChatError):
    """The model does not want to answer. Asking again would be pushing it."""

    def __init__(self, usage: Usage | None = None) -> None:
        super().__init__("chat_refused", is_temporary=False, usage=usage)


class UnusableAnswerError(ChatError):
    """An answer that breaks a rule. `rule` names it, for one more try."""

    def __init__(self, rule: str, usage: Usage | None = None) -> None:
        super().__init__("chat_unusable_answer", is_temporary=False, usage=usage)
        self.rule = rule
