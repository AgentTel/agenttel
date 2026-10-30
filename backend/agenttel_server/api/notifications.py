"""Notification channel and history endpoints."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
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
from agenttel_server.platform.channel_secrets import (
    ChannelConfigError,
    apply_config_edit,
    mask_config,
    new_config,
)

logger = logging.getLogger(__name__)

router = APIRouter()


# ------------------------------------------------------------------
# Request body for creating a channel
# ------------------------------------------------------------------


class CreateChannelBody(BaseModel):
    channel_type: str  # "slack", "email", "webhook", "in_app"
    enabled: bool = True
    config: dict = Field(default_factory=dict)


class UpdateChannelBody(BaseModel):
    """Fields to change. ``config`` is a JSON Merge Patch of the stored config's top-level keys.

    A key sent as null is removed, a key left out keeps its stored value, and a
    key sent replaces the stored value whole (a headers map too). A secret sent
    back exactly as config_display shows it, at the same place, keeps its stored
    value.
    """

    enabled: bool | None = None
    config: dict | None = None


def channel_view(channel: NotificationChannel) -> dict:
    """A channel as the API returns it: secrets masked, never the stored values.

    A read-only demo shows no config at all (hide_channel_config).
    """
    data = channel.model_dump(exclude={"config"})
    masked = mask_config(channel.config, channel.channel_type)
    data["config_display"] = masked
    data["config"] = masked  # deprecated alias: older clients read config
    return hide_channel_config(data)


def channel_config_error(exc: ChannelConfigError) -> JSONResponse:
    """The 422 for a channel config that can't be saved, on both channel APIs.

    ``error.code`` is ``masked_secret``, ``destination_changed``,
    ``invalid_headers`` or ``invalid_config``; ``error.field`` the dotted path;
    ``error.message`` and ``detail`` the same plain sentence.
    """
    message = str(exc)
    return JSONResponse(status_code=422, content={
        "data": None,
        "error": {"code": exc.code, "message": message, "field": exc.field},
        "detail": message,
    })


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
        data=[channel_view(ch) for ch in channels],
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
    try:
        config = new_config(body.config, body.channel_type)
    except ChannelConfigError as exc:
        return channel_config_error(exc)
    channel = NotificationChannel(
        id=str(ULID()),
        channel_type=body.channel_type,
        enabled=body.enabled,
        config=config,
    )
    await storage.save_channel(channel)
    return {"data": channel_view(channel)}


@router.get(
    "/channels/{channel_id}",
    response_model=NotificationChannelEnvelope,
    summary="Get a notification channel",
    description="One channel, with secrets masked in config_display.",
)
async def get_channel(channel_id: str) -> dict:
    channel = await storage.get_channel(channel_id)
    if channel is None:
        raise HTTPException(status_code=404, detail=f"Channel {channel_id} not found")
    return {"data": channel_view(channel)}


@router.patch(
    "/channels/{channel_id}",
    response_model=NotificationChannelEnvelope,
    summary="Update a notification channel",
    description="Turn a channel on or off, or change its config. ``config`` is a JSON Merge "
    "Patch of the top-level keys: a key sent as null is removed, a key left out keeps its "
    "stored value, a key sent replaces it whole (a headers map too). A secret sent back "
    "exactly as config_display shows it, at the same place, keeps its stored value. Any other "
    "mask (moved, out of date, one the edit would show, or one with something added such as "
    "``https://`` or ``Bearer `` where the value is shown masked) is a 422 ``masked_secret``, "
    "and keeping a stored secret while changing where the channel's dispatcher sends (a "
    "webhook's url, Slack's webhook_url, email's smtp_host or smtp_port, where a missing or "
    "null one means localhost:587, or turning email's use_tls off) is a 422 "
    "``destination_changed``: send the full values. A Host or other routing header is a 422 "
    "``invalid_headers``; a key that isn't a plain field name, a config over 64 KB, 1000 "
    "values or 16 levels, or a Slack config with both url and webhook_url, a 422 "
    "``invalid_config``. On a Slack channel, url is webhook_url when that isn't sent too. The "
    "422 body is ``{data: null, error: {code, message, field}, detail}``.",
)
async def update_channel(channel_id: str, body: UpdateChannelBody) -> dict:
    channel = await storage.get_channel(channel_id)
    if channel is None:
        raise HTTPException(status_code=404, detail=f"Channel {channel_id} not found")
    changes: dict = {}
    if body.enabled is not None:
        changes["enabled"] = body.enabled
    if body.config is not None:
        try:
            changes["config"] = apply_config_edit(
                channel.config, body.config, partial=True, channel_type=channel.channel_type,
            )
        except ChannelConfigError as exc:
            return channel_config_error(exc)
    if changes:
        channel = channel.model_copy(update=changes)
        await storage.save_channel(channel)
    return {"data": channel_view(channel)}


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
    description="Send one test message through the channel. Answers "
    "``{delivered, message}``: whether it arrived and, in plain words, what happened "
    "(\"Delivered to #reliability\", \"Slack said the webhook is gone (404)\"). "
    "Never the receiver's response body or the channel's URL. The channel keeps the "
    "outcome: every channel response carries ``last_test_status`` (``delivered`` or "
    "``failed``) and ``last_test_at`` (ISO-8601, UTC).",
    response_model=dict,
)
async def test_channel(channel_id: str) -> dict:
    target = await storage.get_channel(channel_id)
    if target is None:
        raise HTTPException(status_code=404, detail=f"Channel {channel_id} not found")

    from agenttel_server.platform.notifications import notification_service

    try:
        result = await notification_service.test_channel(target)
    except Exception:
        logger.warning("Test notification through channel %s failed", channel_id, exc_info=True)
        data = {"delivered": False, "message": "The test message wasn't sent: AgentTel hit an error"}
    else:
        data = {"delivered": result.delivered, "message": result.message}
    await storage.record_channel_test(
        channel_id, "delivered" if data["delivered"] else "failed", datetime.now(timezone.utc).isoformat(),
    )
    return {"data": {**data, "channel_id": channel_id}, "error": None}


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
