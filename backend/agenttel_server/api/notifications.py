"""Notification channel and history endpoints."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from ulid import ULID

from agenttel_server.api.schemas import (
    NotificationChannelEnvelope,
    NotificationChannelListResponse,
    NotificationListResponse,
)
from agenttel_server.data.storage import storage
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.models.pagination import PaginatedResponse, PaginationMeta, PaginationParams

logger = logging.getLogger(__name__)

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
# Channel test
# ------------------------------------------------------------------


@router.post(
    "/channels/{channel_id}/test",
    summary="Send a test notification",
    description="Send a test message through the specified notification channel "
    "to verify configuration.",
    response_model=dict,
)
async def test_channel(channel_id: str) -> dict:
    channels = await storage.list_channels(limit=1000, offset=0)
    target = next((ch for ch in channels if ch.id == channel_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail=f"Channel {channel_id} not found")

    try:
        from app.notifications.service import notification_service

        await notification_service.send(
            channel=target,
            subject="AgentTel Test Notification",
            message="This is a test notification from AgentTel Platform.",
        )
        return {"data": {"success": True, "channel_id": channel_id}, "error": None}
    except Exception as exc:
        return {"data": {"success": False, "error": str(exc)}, "error": None}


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


# ------------------------------------------------------------------
# Inbox (in-app notifications)
# ------------------------------------------------------------------


@router.get(
    "/inbox",
    summary="List inbox notifications",
    description="Return in-app notifications for the current tenant. "
    "Supports pagination and unread count.",
    response_model=dict,
)
async def list_inbox(
    unread_only: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    # Storage layer not yet implemented — return empty array
    # Frontend expects data to be NotificationInboxItem[]
    return {
        "data": [],
        "error": None,
    }


@router.post(
    "/{notification_id}/read",
    summary="Mark notification as read",
    description="Mark a single notification as read.",
    response_model=dict,
)
async def mark_read(notification_id: str) -> dict:
    # Storage layer not yet implemented
    return {"data": {"read": True}, "error": None}


@router.post(
    "/mark-all-read",
    summary="Mark all notifications as read",
    description="Mark all unread notifications as read for the current tenant.",
    response_model=dict,
)
async def mark_all_read() -> dict:
    # Storage layer not yet implemented
    return {"data": {"marked_read": 0}, "error": None}


# ------------------------------------------------------------------
# Event routing configuration
# ------------------------------------------------------------------


class EventRoutingConfig(BaseModel):
    """Maps event types to notification channels with quiet hours."""

    routing: dict = Field(
        default_factory=dict,
        description="Map of event_type to list of channel IDs",
    )
    quiet_hours: dict = Field(
        default_factory=dict,
        description="Quiet hours config: enabled, start_hour, end_hour, timezone",
    )


@router.get(
    "/routing",
    summary="Get event routing configuration",
    description="Returns the event-to-channel routing config and quiet hours.",
    response_model=dict,
)
async def get_routing() -> dict:
    # Storage layer not yet implemented
    return {"data": {"routing": {}, "quiet_hours": {}}, "error": None}


@router.post(
    "/routing",
    summary="Update event routing configuration",
    description="Set which notification channels receive which event types. "
    "Also configures quiet hours.",
    response_model=dict,
)
async def update_routing(body: EventRoutingConfig) -> dict:
    # Storage layer not yet implemented
    return {"data": body.model_dump(), "error": None}
