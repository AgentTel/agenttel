"""Notification channel and history endpoints."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from ulid import ULID

from app.data.storage import storage
from app.models.notification import NotificationChannel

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


@router.get("/channels", response_model=dict)
async def list_channels() -> dict:
    channels = await storage.list_channels()
    return {"data": [ch.model_dump() for ch in channels]}


@router.post("/channels", response_model=dict)
async def create_channel(body: CreateChannelBody) -> dict:
    channel = NotificationChannel(
        id=str(ULID()),
        channel_type=body.channel_type,
        enabled=body.enabled,
        config=body.config,
    )
    await storage.save_channel(channel)
    return {"data": channel.model_dump()}


@router.delete("/channels/{channel_id}", response_model=dict)
async def delete_channel(channel_id: str) -> dict:
    deleted = await storage.delete_channel(channel_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Channel {channel_id} not found")
    return {"data": {"deleted": channel_id}}


# ------------------------------------------------------------------
# Notification history
# ------------------------------------------------------------------


@router.get("", response_model=dict)
async def list_notifications(limit: int = 50) -> dict:
    records = await storage.list_notifications(limit=limit)
    return {"data": [r.model_dump() for r in records]}
