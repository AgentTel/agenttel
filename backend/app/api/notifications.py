"""Notification channel and history endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from ulid import ULID

from app.api.schemas import (
    NotificationChannelEnvelope,
    NotificationChannelListResponse,
    NotificationListResponse,
)
from app.data.storage import storage
from app.models.notification import NotificationChannel
from app.models.pagination import PaginatedResponse, PaginationMeta, PaginationParams

router = APIRouter()


# ------------------------------------------------------------------
# Request body for creating a channel
# ------------------------------------------------------------------


class CreateChannelBody(BaseModel):
    channel_type: str  # "slack", "email", "webhook", "in_app"
    enabled: bool = True
    config: dict = Field(default_factory=dict)


# ------------------------------------------------------------------
# Channel CRUD
# ------------------------------------------------------------------


@router.get(
    "/channels",
    response_model=NotificationChannelListResponse,
    summary="List notification channels",
    description="Return a paginated list of configured notification channels. "
    "Supports filtering by channel type and enabled status.",
)
async def list_channels(
    channel_type: str | None = None,
    enabled: bool | None = None,
    pagination: PaginationParams = Depends(),
) -> dict:
    total = await storage.count_channels(channel_type=channel_type, enabled=enabled)
    channels = await storage.list_channels(
        channel_type=channel_type,
        enabled=enabled,
        limit=pagination.limit,
        offset=pagination.offset,
        sort_by=pagination.sort_by,
        sort_order=pagination.sort_order,
    )
    return PaginatedResponse(
        data=[ch.model_dump() for ch in channels],
        meta=PaginationMeta(
            total=total,
            limit=pagination.limit,
            offset=pagination.offset,
            has_more=(pagination.offset + pagination.limit) < total,
        ),
    ).model_dump()


@router.post(
    "/channels",
    response_model=NotificationChannelEnvelope,
    summary="Create a notification channel",
    description="Configure a new notification channel (slack, email, webhook, or in_app).",
)
async def create_channel(body: CreateChannelBody) -> dict:
    channel = NotificationChannel(
        id=str(ULID()),
        channel_type=body.channel_type,
        enabled=body.enabled,
        config=body.config,
    )
    await storage.save_channel(channel)
    return {"data": channel.model_dump()}


@router.delete(
    "/channels/{channel_id}",
    response_model=dict,
    summary="Delete a notification channel",
    description="Remove a notification channel by its ID.",
)
async def delete_channel(channel_id: str) -> dict:
    deleted = await storage.delete_channel(channel_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Channel {channel_id} not found")
    return {"data": {"deleted": channel_id}}


# ------------------------------------------------------------------
# Notification history
# ------------------------------------------------------------------


@router.get(
    "",
    response_model=NotificationListResponse,
    summary="List notification history",
    description="Return a paginated list of notification delivery records. "
    "Supports filtering by channel type and delivery status.",
)
async def list_notifications(
    channel_type: str | None = None,
    status: str | None = None,
    pagination: PaginationParams = Depends(),
) -> dict:
    total = await storage.count_notifications(
        channel_type=channel_type, status=status,
    )
    records = await storage.list_notifications(
        limit=pagination.limit,
        offset=pagination.offset,
        channel_type=channel_type,
        status=status,
        sort_by=pagination.sort_by,
        sort_order=pagination.sort_order,
    )
    return PaginatedResponse(
        data=[r.model_dump() for r in records],
        meta=PaginationMeta(
            total=total,
            limit=pagination.limit,
            offset=pagination.offset,
            has_more=(pagination.offset + pagination.limit) < total,
        ),
    ).model_dump()
