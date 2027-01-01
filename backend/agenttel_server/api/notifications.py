"""Notification channel and history endpoints."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from ulid import ULID

from agenttel_server.api.schemas import (
    NotificationChannelEnvelope,
    NotificationChannelListResponse,
    NotificationListResponse,
)
from agenttel_server.auth.dependencies import get_current_user, require_role
from agenttel_server.auth.models import Role, UserResponse
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.middleware.read_only_demo import hide_channel_config, hide_delivery_note
from agenttel_server.models.notification import NotificationChannel, NotificationRecord
from agenttel_server.models.pagination import (
    MAX_OFFSET,
    PaginatedResponse,
    PaginationMeta,
    PaginationParams,
)
from agenttel_server.platform.audit import audit_logger
from agenttel_server.platform.audit_labels import ACTION_LABELS
from agenttel_server.platform.channel_secrets import (
    PAGERDUTY_KEYED,
    ChannelConfigError,
    apply_config_edit,
    changed_config_keys,
    check_config_size,
    hide_recipients,
    mask_config,
    new_config,
)
from agenttel_server.platform.context import is_install_tenant
from agenttel_server.platform.destinations import check_destinations

logger = logging.getLogger(__name__)

router = APIRouter()

# Changing a channel needs an admin: where it sends decides where incident data
# goes, as base_url does for the LLM key. Reads stay open to anyone signed in, masked.
channel_admin = require_role(Role.ADMIN)

# Postgres text can't hold a NUL character: it never names anything, and asking for it is an error.
NUL = "\x00"
_NO_NUL = r"^[^\x00]*$"


# ------------------------------------------------------------------
# Request body for creating a channel
# ------------------------------------------------------------------


class CreateChannelBody(BaseModel):
    channel_type: str  # "slack", "email", "webhook", "pagerduty", "in_app"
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


def _without_keyed(config: dict, channel_type: str) -> dict:
    """A PagerDuty channel's config without what the server keeps in it for itself (``PAGERDUTY_KEYED``)."""
    return {key: value for key, value in config.items() if channel_type != "pagerduty" or key != PAGERDUTY_KEYED}


def channel_view(channel: NotificationChannel, user: UserResponse) -> dict:
    """A channel as the API returns it: secrets masked, never the stored values.

    Only an admin sees who an email goes to. A read-only demo shows no config at all (hide_channel_config).
    """
    data = channel.model_dump(exclude={"config"})
    masked = mask_config(_without_keyed(channel.config, channel.channel_type), channel.channel_type)
    if user.role != Role.ADMIN:
        masked = hide_recipients(masked)
    data["config_display"] = masked
    data["config"] = masked  # deprecated alias: older clients read config
    return hide_channel_config(data)


def _record_view(record: NotificationRecord, user: UserResponse) -> dict:
    """A delivery record as the API returns it: a digest names one person as its recipient, which only an admin sees."""
    data = hide_delivery_note(record.model_dump())
    if user.role != Role.ADMIN and "@" in record.recipient:
        data["recipient"] = "…"
    return data


def channel_config_error(exc: ChannelConfigError) -> JSONResponse:
    """The 422 for a channel config that can't be saved.

    ``error.code`` is ``masked_secret``, ``destination_changed``,
    ``destination_not_allowed``, ``invalid_headers`` or ``invalid_config``;
    ``error.field`` the dotted path; ``error.message`` and ``detail`` the same
    plain sentence.
    """
    message = str(exc)
    return JSONResponse(status_code=422, content={
        "data": None,
        "error": {"code": exc.code, "message": message, "field": exc.field},
        "detail": message,
    })


def new_channel_config(config: dict, channel_type: str) -> dict:
    """A new channel's config to save: readable, no mask, and a destination this install sends to."""
    check_config_size({"channel_type": channel_type})  # the type is stored and answered with, as the config is
    if NUL in channel_type:
        raise ChannelConfigError("channel_type", "channel_type can't hold a NUL character")
    saved = new_config(config, channel_type)
    check_destinations(saved, channel_type)
    return saved


def edited_channel_config(stored: dict, update: dict, *, channel_type: str | None) -> dict:
    """The config to save for an edit: ``apply_config_edit``, and a destination this install sends to."""
    saved = apply_config_edit(stored, update, partial=True, channel_type=channel_type)
    check_destinations(saved, channel_type)
    return saved


_SHOWN_CHANNEL_TYPES = frozenset({"slack", "email", "webhook", "in_app", "pagerduty"})


async def audit_channel_action(
    user: UserResponse,
    action_type: str,
    channel_id: str,
    channel_type: str | None,
    *,
    changed: list[str] | None = None,
    status: str = "executed",
) -> None:
    """Record a person's change to a channel. Which keys changed, never a value."""
    kind = channel_type if channel_type in _SHOWN_CHANNEL_TYPES else "other"
    description = f"{ACTION_LABELS[action_type]} ({kind})"
    input_data: dict[str, object] = {"channel_id": channel_id, "channel_type": kind}
    if changed is not None:
        description = f"{description}: {', '.join(changed)}"
        input_data["changed_keys"] = changed
    await audit_logger.log_action(
        agent_id="notification-channels",
        action_type=action_type,
        description=description,
        input_data=input_data,
        status=status,
        person=user.username,
    )


async def _stored_channel(channel_id: str) -> NotificationChannel:
    """The channel with this id; 404 when there is none."""
    channel = None if NUL in channel_id else await storage.get_channel(channel_id)
    if channel is None:
        raise HTTPException(status_code=404, detail=f"Channel {channel_id} not found")
    return channel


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
    channel_type: str | None = Query(None, pattern=_NO_NUL),
    enabled: bool | None = None,
    pagination: PaginationParams = Depends(),
    user: UserResponse = Depends(get_current_user),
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
        data=[channel_view(ch, user) for ch in channels],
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
    description="Configure a new notification channel (slack, email, webhook, pagerduty, or in_app). "
    "A pagerduty channel needs a routing_key of 32 letters and digits, the service's Events API v2 integration "
    "key, and takes a region of us (the default) or eu; anything else is a 422 invalid_config naming routing_key "
    "or region. The routing_key is a secret: never shown back, only as …a1b2. Admins only.",
)
async def create_channel(body: CreateChannelBody, user: UserResponse = Depends(channel_admin)) -> dict:
    try:
        config = new_channel_config(_without_keyed(body.config, body.channel_type), body.channel_type)
    except ChannelConfigError as exc:
        return channel_config_error(exc)
    channel = NotificationChannel(
        id=str(ULID()),
        channel_type=body.channel_type,
        enabled=body.enabled,
        config=config,
    )
    await storage.save_channel(channel)
    await audit_channel_action(
        user, action_type="add_notification_channel", channel_id=channel.id, channel_type=channel.channel_type,
    )
    return {"data": channel_view(channel, user)}


@router.get(
    "/channels/{channel_id}",
    response_model=NotificationChannelEnvelope,
    summary="Get a notification channel",
    description="One channel, with secrets masked in config_display.",
)
async def get_channel(channel_id: str, user: UserResponse = Depends(get_current_user)) -> dict:
    return {"data": channel_view(await _stored_channel(channel_id), user)}


async def _close_alerts_left_behind(before: NotificationChannel, now: NotificationChannel | None) -> None:
    """An edit that gives a PagerDuty channel another key or region resolves what the old one has open, and so does
    removing the channel (``now`` None). It's saved by then, so a failure here is logged and doesn't fail it."""
    from agenttel_server.platform.notifications import notification_service

    if now is not None and notification_service.account(before) == notification_service.account(now):
        return
    try:
        await notification_service.close_alerts(before)
    except Exception as exc:
        logger.warning("Couldn't resolve the alerts channel %s left open: %s", before.id, type(exc).__name__)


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
    "null one means localhost:587, or turning email's use_tls or verify_ssl off, PagerDuty's "
    "region, where a missing or null one means us) is a 422 "
    "``destination_changed``: send the full values. A PagerDuty routing_key the edit sends must be "
    "32 letters and digits and a region us or eu, else a 422 ``invalid_config`` naming it. A destination that is a private or internal "
    "address or a local name is a 422 ``destination_not_allowed``; a name is checked only at send. A Host or other routing header, or a header "
    "name that isn't an RFC 7230 token, is a 422 ``invalid_headers``; a key that isn't a plain "
    "field name, a config over 64 KB, 1000 values or 16 levels, or a Slack config with both "
    "url and webhook_url, a 422 ``invalid_config``. On a Slack channel, url is webhook_url "
    "when that isn't sent too. The 422 body is ``{data: null, error: {code, message, field}, "
    "detail}``. Admins only.",
)
async def update_channel(
    channel_id: str, body: UpdateChannelBody, user: UserResponse = Depends(channel_admin),
) -> dict:
    from agenttel_server.platform.notifications import notification_service

    channel = await _stored_channel(channel_id)
    changes: dict = {}
    changed: list[str] = []
    if body.enabled is not None:
        changes["enabled"] = body.enabled
        if body.enabled != channel.enabled:
            changed.append("enabled")
    if body.config is not None:
        try:
            stored = _without_keyed(channel.config, channel.channel_type)
            changes["config"] = edited_channel_config(
                stored, _without_keyed(body.config, channel.channel_type), channel_type=channel.channel_type,
            )
        except ChannelConfigError as exc:
            return channel_config_error(exc)
        changed += changed_config_keys(stored, changes["config"], channel.channel_type)
    if changes:
        before, channel = channel, channel.model_copy(update=changes)
        if notification_service.account(before) != notification_service.account(channel):
            channel.config = {**channel.config, PAGERDUTY_KEYED: uuid4().hex[:8]}
        elif channel.channel_type == "pagerduty" and PAGERDUTY_KEYED in before.config:
            channel.config = {**channel.config, PAGERDUTY_KEYED: before.config[PAGERDUTY_KEYED]}
        await storage.save_channel(channel)
        await _close_alerts_left_behind(before, channel)
    if changed:
        await audit_channel_action(
            user, action_type="change_notification_channel", channel_id=channel_id,
            channel_type=channel.channel_type, changed=changed,
        )
    return {"data": channel_view(channel, user)}


@router.delete(
    "/channels/{channel_id}",
    response_model=dict,
    summary="Delete a notification channel",
    description="Remove a notification channel by its ID. Admins only.",
)
async def delete_channel(channel_id: str, user: UserResponse = Depends(channel_admin)) -> dict:
    channel = await _stored_channel(channel_id)
    if not await storage.delete_channel(channel_id):
        raise HTTPException(status_code=404, detail=f"Channel {channel_id} not found")
    await _close_alerts_left_behind(channel, None)
    await audit_channel_action(
        user, action_type="remove_notification_channel", channel_id=channel_id, channel_type=channel.channel_type,
    )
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
    "A PagerDuty channel's Test sends a test alert and then its resolve, so the service shows one alert, "
    "already resolved; delivered says PagerDuty took both. A PagerDuty channel gets burn alerts only: a "
    "trigger when one fires and a resolve when it clears, never a request for approval or any other message. "
    "Never the receiver's response body or the channel's URL. A destination that is a private or "
    "internal address or a local name gets \"This destination isn't allowed\", a name refused for "
    "what it resolves to or that doesn't resolve \"Couldn't deliver to this destination\", an email "
    "channel with no mail server \"No mail server is set for this channel\", and nothing is "
    "contacted. The channel keeps the outcome: every channel response carries ``last_test_status`` "
    "(``delivered`` or ``failed``) and ``last_test_at`` (ISO-8601, UTC). Admins only.",
    response_model=dict,
)
async def test_channel(channel_id: str, user: UserResponse = Depends(channel_admin)) -> dict:
    target = await _stored_channel(channel_id)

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
    await audit_channel_action(
        user, action_type="test_notification_channel", channel_id=channel_id,
        channel_type=target.channel_type, status="executed" if data["delivered"] else "failed",
    )
    return {"data": {**data, "channel_id": channel_id}, "error": None}


# ------------------------------------------------------------------
# What this install can send
# ------------------------------------------------------------------


@router.get(
    "/capabilities",
    summary="What this install can send",
    description="``email_available`` is true when the server has a mail server of its own "
    "(``SMTP_HOST``) and the caller is in the install's own tenant, the only one it serves, so a "
    "screen can offer email. False in a read-only demo. It says nothing about the mail server itself.",
    response_model=dict,
)
async def get_capabilities(_user: UserResponse = Depends(get_current_user)) -> dict:
    email_available = bool(settings.smtp_host.strip()) and is_install_tenant() and not settings.read_only_demo
    return {"data": {"email_available": email_available}, "error": None}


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
    channel_type: str | None = Query(None, pattern=_NO_NUL),
    status: str | None = Query(None, pattern=_NO_NUL),
    pagination: PaginationParams = Depends(),
    user: UserResponse = Depends(get_current_user),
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
        data=[_record_view(r, user) for r in records],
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
    offset: int = Query(0, ge=0, le=MAX_OFFSET),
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
    if NUL in notification_id or not await storage.mark_inbox_read(user.id, notification_id):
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
