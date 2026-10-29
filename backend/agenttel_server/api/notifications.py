"""Notification channel and history endpoints."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from ulid import ULID

from agenttel_server.api.schemas import (
    NotificationChannelEnvelope,
    NotificationChannelListResponse,
    NotificationListResponse,
)
from agenttel_server.auth.dependencies import get_current_user
from agenttel_server.auth.models import UserResponse
from agenttel_server.data.storage import storage
from agenttel_server.middleware.read_only_demo import hide_channel_config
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
        # A read-only demo shows no channel config; masking it for everyone lands separately.
        data=[hide_channel_config(ch.model_dump()) for ch in channels],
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

    from agenttel_server.platform.notifications import notification_service

    try:
        delivered = await notification_service.test_channel(target)
    except Exception as exc:
        logger.warning("Test notification through channel %s failed", channel_id, exc_info=True)
        return {"data": {"success": False, "channel_id": channel_id, "error": str(exc)}, "error": None}
    if not delivered:
        return {
            "data": {"success": False, "channel_id": channel_id, "error": "The channel didn't accept the message"},
            "error": None,
        }
    return {"data": {"success": True, "channel_id": channel_id}, "error": None}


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
    description="In-app notifications for the current tenant, newest first, each with "
    "whether the signed-in user has read it. ``meta.unread`` is the user's unread count.",
    response_model=dict,
)
async def list_inbox(
    unread_only: bool = False,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    user: UserResponse = Depends(get_current_user),
) -> dict:
    rows = await storage.list_inbox(user.id, unread_only=unread_only, limit=limit, offset=offset)
    return {
        "data": [
            {
                "id": record.id,
                "type": record.event_type,
                "title": record.subject,
                "body": record.body,
                "severity": record.severity,
                "link": record.link,
                "read": read,
                "created_at": record.created_at,
            }
            for record, read in rows
        ],
        "error": None,
        "meta": {"unread": await storage.count_unread_inbox(user.id)},
    }


@router.post(
    "/{notification_id}/read",
    summary="Mark notification as read",
    description="Mark one in-app notification as read for the signed-in user.",
    response_model=dict,
)
async def mark_read(notification_id: str, user: UserResponse = Depends(get_current_user)) -> dict:
    if not await storage.mark_inbox_read(user.id, notification_id):
        raise HTTPException(status_code=404, detail=f"Notification {notification_id} not found")
    return {"data": {"read": True}, "error": None}


@router.post(
    "/mark-all-read",
    summary="Mark all notifications as read",
    description="Mark every in-app notification as read for the signed-in user.",
    response_model=dict,
)
async def mark_all_read(user: UserResponse = Depends(get_current_user)) -> dict:
    return {"data": {"marked_read": await storage.mark_all_inbox_read(user.id)}, "error": None}
