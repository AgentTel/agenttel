"""Shared pagination models and FastAPI dependency."""

from __future__ import annotations

from typing import Any

from fastapi import Query
from pydantic import BaseModel

# The largest offset a list takes: past this Postgres can't read it, and no list is that long.
MAX_OFFSET = 2**31 - 1


class PaginationMeta(BaseModel):
    """Metadata about the paginated response."""

    total: int
    limit: int
    offset: int
    has_more: bool


class PaginatedResponse(BaseModel):
    """Standard paginated response envelope."""

    data: list[Any]
    meta: PaginationMeta
    error: None = None


class PaginationParams:
    """Extracted from query parameters via FastAPI dependency injection."""

    def __init__(
        self,
        limit: int = Query(50, ge=1, le=200, description="Maximum items to return"),
        offset: int = Query(0, ge=0, le=MAX_OFFSET, description="Number of items to skip"),
        sort_by: str | None = Query(None, description="Field name to sort by"),
        sort_order: str = Query("desc", pattern="^(asc|desc)$", description="Sort direction"),
    ) -> None:
        self.limit = limit
        self.offset = offset
        self.sort_by = sort_by
        self.sort_order = sort_order
