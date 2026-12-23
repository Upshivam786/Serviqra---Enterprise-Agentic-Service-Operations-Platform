"""Paging parameters shared by the list routes."""

from typing import Annotated

from fastapi import Query

# PostgreSQL cannot take an arbitrarily large offset, and deep ones are slow.
MAX_OFFSET = 10_000

PageOffset = Annotated[int, Query(ge=0, le=MAX_OFFSET)]
