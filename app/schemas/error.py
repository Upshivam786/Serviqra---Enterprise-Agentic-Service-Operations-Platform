"""Error responses, as documented in OpenAPI."""

from collections import defaultdict
from typing import Any

from pydantic import BaseModel, Field

from app.services.errors import DomainError


class DomainErrorResponse(BaseModel):
    detail: str = Field(description="Message for people; the wording may change")
    code: str = Field(description="Stable identifier for programs")


class ValidationErrorItem(BaseModel):
    type: str
    loc: list[str | int]
    msg: str


class ValidationErrorResponse(BaseModel):
    """The request is malformed. These errors carry no code."""

    detail: list[ValidationErrorItem]


def error_responses(*errors: type[DomainError]) -> dict[int | str, dict[str, Any]]:
    """Document the domain errors a route can answer with, one example per code."""
    by_status: dict[int, list[type[DomainError]]] = defaultdict(list)
    for error in errors:
        by_status[int(error.status)].append(error)
    responses: dict[int | str, dict[str, Any]] = {}
    for status, group in by_status.items():
        responses[status] = {
            # Request validation also answers 422, in its own shape.
            "model": DomainErrorResponse | ValidationErrorResponse
            if status == 422
            else DomainErrorResponse,
            "description": group[0].status.phrase,
            "content": {
                "application/json": {
                    "examples": {
                        error.code: {"value": {"detail": error.message, "code": error.code}}
                        for error in group
                    }
                }
            },
        }
    return responses
