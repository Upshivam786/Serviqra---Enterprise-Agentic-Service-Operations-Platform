"""Runs one tool call: checks it, limits its time, records it and shapes the answer.

Two checks decide about a call: whether this agent may use this tool at all, by the
table in `agents`, and whether the person may do this, by the services. Both must
say yes. The caller's identity and the request ID come from the server, in ToolContext.
Nothing in the arguments, or in any text a tool reads, can change who is
calling, which tool runs or what is allowed.
"""

import json
import logging
import time
from collections.abc import Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from typing import Any, Protocol
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db import TimeLimitExceededError, is_database_away, time_limit
from app.services import tool_calls
from app.services.approval_policy import ApprovalRules
from app.services.caller import load_caller_context
from app.services.errors import (
    CaseNotFoundError,
    ConcurrentUpdateError,
    DocumentPermissionError,
    DomainError,
    SearchLimitError,
    SearchUnavailableError,
    StaleCaseError,
)
from app.services.knowledge_search import SearchEngine, build_search_engine
from app.services.orders import OrderNotFoundError
from app.tools.agents import TOOLS_OF, Agent
from app.tools.registry import REGISTRY, ReadTool, WriteTool
from app.tools.schemas import (
    OrderInput,
    Retry,
    SearchCompanyPolicyInput,
    ToolError,
    ToolInput,
    ToolResult,
)

logger = logging.getLogger(__name__)

UNKNOWN_FIELD = "(unknown field)"
FAILURE_AUDIT_SECONDS = 5  # on top of the call, which may have used all of its own time
_QUERY_CANCELED = "57014"
_RETRIES: Mapping[type[DomainError], Retry] = {
    ConcurrentUpdateError: Retry.SAME_REQUEST,
    StaleCaseError: Retry.READ_AGAIN,
    SearchUnavailableError: Retry.SAME_REQUEST,
}
# What a user without any access is told. For a case, that it does not exist.
_NO_ACCESS: Mapping[type[ToolInput], type[Exception]] = {
    OrderInput: OrderNotFoundError,
    SearchCompanyPolicyInput: DocumentPermissionError,
}


@dataclass(frozen=True)
class ToolContext:
    """Who is calling, and which call this is. Only the server makes one."""

    user_id: UUID  # the signed-in user, from authentication
    request_id: UUID  # the same when a call is repeated, new for every other call
    # The step of a workflow that calls. None is code that acts directly for the person.
    agent: Agent | None = None
    run_id: UUID | None = None  # of the workflow. An agent needs it to change something


class SessionFactory(Protocol):
    def __call__(self) -> AbstractContextManager[Session]: ...


class _InvalidCallError(Exception):
    def __init__(self, error: ToolError) -> None:
        super().__init__(error.code)
        self.error = error


class ToolRunner:
    def __init__(
        self,
        session_factory: SessionFactory,
        rules: ApprovalRules,
        *,
        hash_key: bytes,
        timeout_seconds: float,
        search_engine: SearchEngine | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._rules = rules
        self._hash_key = hash_key
        self._timeout_seconds = timeout_seconds
        self._search_engine = search_engine

    @classmethod
    def of(
        cls, settings: Settings, session_factory: SessionFactory, *, for_customers: bool = False
    ) -> "ToolRunner":
        """`for_customers` narrows searches to what customers may read too."""
        engine = build_search_engine(settings)
        return cls(
            session_factory,
            ApprovalRules.of(settings),
            hash_key=settings.tool_call_key,
            timeout_seconds=settings.tool_timeout_seconds,
            search_engine=engine and replace(engine, for_customers=for_customers),
        )

    def call(self, context: ToolContext, tool: str, arguments: Mapping[str, Any]) -> ToolResult:
        """Run a tool. Never raises: every problem is a structured error."""
        started = time.monotonic()
        found = REGISTRY.get(tool) if isinstance(tool, str) else None
        # A name that is not ours is untrusted text: it is never recorded.
        name = found.name if found else "unknown"
        try:
            if found is None:
                raise _InvalidCallError(_error("unknown_tool", "There is no such tool."))
            _check_agent(context, found)
            inputs = _parse(found, arguments)
            result, outcome = self._run(context, found, inputs)
            answer = ToolResult(result=result)
        except Exception as exc:
            error = _error_for(exc, name, context.request_id)
            answer, outcome = ToolResult(error=error), error.code
            self._record_failure(context, name, outcome)
        by_agent = {"agent": context.agent.value} if context.agent else {}
        logger.info(
            "tool called",
            extra={
                "tool": name,
                "tool_request_id": str(context.request_id),
                "user_id": str(context.user_id),
                "outcome": outcome,
                "duration_ms": round((time.monotonic() - started) * 1000, 2),
            }
            | by_agent,
        )
        return answer

    def _run(
        self, context: ToolContext, tool: ReadTool | WriteTool, inputs: Any
    ) -> tuple[dict[str, Any], str]:
        with self._session_factory() as session, time_limit(session, self._timeout_seconds):
            try:
                caller = load_caller_context(session, context.user_id)
                if caller is None:
                    # No access at all any more: everything is hidden from them.
                    raise _NO_ACCESS.get(tool.input, CaseNotFoundError)
                if isinstance(tool, ReadTool):
                    result = tool.read(session, caller, self._search_engine, inputs).model_dump(
                        mode="json"
                    )
                    tool_calls.record_call(
                        session,
                        tool.name,
                        caller.user_id,
                        context.request_id,
                        tool_calls.SUCCEEDED,
                        by=_named(context),
                    )
                    # Before returning: if this fails, nothing is released.
                    session.commit()
                    return result, tool_calls.SUCCEEDED
                by_run = {"run_id": context.run_id} if context.agent else {}
                return tool_calls.apply_once(
                    session,
                    caller,
                    tool=tool.name,
                    request_id=context.request_id,
                    input_hash=tool_calls.input_hash(
                        self._hash_key, tool.name, inputs.model_dump(mode="json")
                    ),
                    case_id=inputs.case_id,
                    deny_access=lambda who, case: tool.deny_access(who, case, inputs),
                    change=lambda who: tool.change(session, who, self._rules, inputs, **by_run),
                    result_of=tool.result_of,
                    by=_named(context),
                )
            except Exception:
                session.rollback()
                raise

    def _record_failure(self, context: ToolContext, tool: str, code: str) -> None:
        """In a transaction of its own, because the call's was rolled back."""
        try:
            with self._session_factory() as session, time_limit(session, FAILURE_AUDIT_SECONDS):
                tool_calls.record_call(
                    session,
                    tool,
                    context.user_id,
                    context.request_id,
                    code,
                    by=_named(context),
                )
                session.commit()
        except Exception as exc:
            logger.error(
                "tool call not audited",
                extra={
                    "tool": tool,
                    "tool_request_id": str(context.request_id),
                    "outcome": code,
                    "error_type": type(exc).__name__,
                },
            )


def _check_agent(context: ToolContext, tool: ReadTool | WriteTool) -> None:
    """The first of the two checks (FR-027). The services make the second one."""
    if context.agent is None:
        return
    may_use = tool.name in TOOLS_OF.get(context.agent, frozenset())
    if not may_use or (isinstance(tool, WriteTool) and context.run_id is None):
        raise _InvalidCallError(_error("tool_not_allowed", "This agent may not use this tool."))


def _named(context: ToolContext) -> dict[str, str]:
    """For the audit record: which agent of which run, if it was one."""
    named = {"agent": context.agent, "run_id": context.run_id}
    return {name: str(value) for name, value in named.items() if value is not None}


def _parse(tool: ReadTool | WriteTool, arguments: Any) -> Any:
    try:
        # Through JSON, so that only what JSON can express is accepted, and strictly.
        return tool.input.model_validate_json(json.dumps(arguments, allow_nan=False))
    except ValidationError as exc:
        known = tool.input.model_fields
        names = {error["loc"][0] if error["loc"] else "" for error in exc.errors()}
        fields = sorted({name if name in known else UNKNOWN_FIELD for name in names if name})
    except (TypeError, ValueError, RecursionError):
        fields = []
    raise _InvalidCallError(_error("invalid_input", "The input is not valid.", fields=fields))


def _error(
    code: str, message: str, retry: Retry = Retry.NO, fields: list[str] | None = None
) -> ToolError:
    return ToolError(code=code, message=message, retry=retry, fields=fields or [])


def _error_for(exc: Exception, tool: str, request_id: UUID) -> ToolError:
    if isinstance(exc, _InvalidCallError):
        return exc.error
    if isinstance(exc, SearchLimitError):
        error = _error(exc.code, exc.message, Retry.SAME_REQUEST)
        return error.model_copy(update={"retry_after_seconds": exc.retry_after_seconds})
    if isinstance(exc, DomainError):
        return _error(exc.code, exc.message, _RETRIES.get(type(exc), Retry.NO))
    if isinstance(exc, OrderNotFoundError):
        return _error("order_not_found", "Order not found.")
    if isinstance(exc, TimeLimitExceededError) or _was_canceled(exc):
        return _error("timeout", "The call took too long.", Retry.SAME_REQUEST)
    if isinstance(exc, PoolTimeoutError) or is_database_away(exc):
        return _error("unavailable", "The service is not available.", Retry.SAME_REQUEST)
    # The type only: messages could hold what the caller or a customer wrote.
    logger.error(
        "tool call failed",
        extra={"tool": tool, "tool_request_id": str(request_id), "error_type": type(exc).__name__},
    )
    return _error("internal_error", "The call could not be completed.")


def _was_canceled(exc: Exception) -> bool:
    return isinstance(exc, DBAPIError) and getattr(exc.orig, "sqlstate", None) == _QUERY_CANCELED
