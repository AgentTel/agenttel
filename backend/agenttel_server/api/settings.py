"""Settings API — platform configuration endpoints.

The LLM settings are one row for the whole install, whichever tenant asks, and
``base_url`` decides where the install's API key is sent. So only the platform
admin (an admin of the install's own tenant) changes or tests them; anyone signed
in reads them, never the key.

    GET  /llm          anyone signed in (the key is never in the answer)
    PUT  /llm          the platform admin
    POST /llm/test     the platform admin
    /business-value, /preferences   per tenant, not built yet (501)
"""

from __future__ import annotations

import logging
import re
import time

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator

from agenttel_server.api.response_models import (
    BusinessValueResponse,
    LLMConfigResponse,
    LLMTestResponse,
    PreferencesResponse,
)
from agenttel_server.auth.dependencies import (
    get_current_user,
    is_platform_admin,
    require_platform_admin,
)
from agenttel_server.auth.models import UserResponse
from agenttel_server.config import settings
from agenttel_server.llm.base import llm_configured, reset_provider

logger = logging.getLogger(__name__)

router = APIRouter()


class LLMConfig(BaseModel):
    """LLM configuration visible to the frontend."""

    provider: str
    model: str
    # OpenAI-compatible server; '' = api.openai.com. A gateway can take its key in
    # the path or query, so only the platform admin reads it (_shown_base_url).
    base_url: str | None
    base_url_set: bool
    api_key_set: bool  # never expose the actual key
    fallback_provider: str
    # Scope toggle — lets operators stop the background agents from consuming
    # LLM quota while interactive chat still has access. Default True.
    background_agents_enabled: bool = True


class LLMConfigUpdate(BaseModel):
    """Updatable LLM fields."""

    provider: str | None = None
    model: str | None = None
    base_url: str | None = None  # '' clears it
    api_key: str | None = None  # write-only
    fallback_provider: str | None = None
    background_agents_enabled: bool | None = None

    @field_validator("base_url")
    @classmethod
    def _http_url(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if not v:
            return v
        if not v.startswith(("http://", "https://")):
            raise ValueError("base_url must start with http:// or https://")
        # Parsed as the provider's client will parse it. Its message repeats the input.
        try:
            url = httpx.URL(v)
        except httpx.InvalidURL:
            raise ValueError("base_url isn't a valid URL") from None
        # The text before the path, as typed: url.host can't be used for this, because
        # the client puts a non-ASCII host into punycode and shows only some of it back.
        authority = re.split(r"[/?#]", v.split("//", 1)[1], maxsplit=1)[0]
        # A login doesn't belong in a URL, and "https://api.openai.com@host" is host.
        if "@" in authority:
            raise ValueError("base_url can't carry a user name or password; put the key in api_key")
        if not url.raw_host:
            raise ValueError("base_url needs a host")
        if not authority.isascii():
            raise ValueError("base_url's host must be ASCII; write an international name in punycode (xn--)")
        return v.rstrip("/")


def _shown_base_url(user: UserResponse) -> str | None:
    """The platform admin reads the base_url; anyone else None, as it is the whole install's.

    In a read-only demo only a platform admin who really signed in reads it: with
    auth off, every anonymous visitor is the default admin.
    """
    if not is_platform_admin(user) or (settings.read_only_demo and not settings.auth_enabled):
        return None
    return settings.llm_base_url


@router.get(
    "/llm",
    summary="Get LLM configuration",
    description="Returns current LLM provider, model, whether an API key is configured, "
    "and killswitch status.",
    response_model=LLMConfigResponse,
)
async def get_llm_config(user: UserResponse = Depends(get_current_user)) -> dict:
    from agenttel_server.platform.llm.killswitch import get_killswitch

    ks = get_killswitch()
    data = LLMConfig(
        provider=settings.llm_provider,
        model=settings.llm_model,
        base_url=_shown_base_url(user),
        base_url_set=bool(settings.llm_base_url),
        api_key_set=bool(settings.llm_api_key),
        fallback_provider=settings.llm_fallback_provider,
        background_agents_enabled=settings.llm_background_agents_enabled,
    ).model_dump()
    data["llm_disabled"] = ks.is_disabled
    data["llm_disabled_reason"] = ks.reason
    data["llm_disabled_at"] = ks.disabled_at.isoformat() if ks.disabled_at else None
    return {"data": data, "error": None}


@router.put(
    "/llm",
    summary="Update LLM configuration",
    description="Platform admin only: the settings are the whole install's. "
    "Update LLM provider, model, base URL, or API key. Changes take effect immediately. "
    "If the LLM killswitch was active and the new config passes a health check, "
    "the killswitch is automatically re-enabled.",
    response_model=LLMConfigResponse,
)
async def update_llm_config(
    body: LLMConfigUpdate,
    # The install's settings, and base_url decides where its API key is sent.
    _user: UserResponse = Depends(require_platform_admin),
) -> dict:
    from agenttel_server.platform.llm.killswitch import get_killswitch

    # Track what changed so we can (a) decide whether to run the connection
    # test (only needed when provider/model/key changed) and (b) persist to
    # DB regardless. The background-agents toggle is cheap and must take
    # effect immediately even without an API key configured.
    provider_changed = False
    toggle_changed = False

    if body.provider is not None and body.provider != settings.llm_provider:
        settings.llm_provider = body.provider
        provider_changed = True

    if body.model is not None and body.model != settings.llm_model:
        settings.llm_model = body.model
        provider_changed = True

    if body.base_url is not None and body.base_url != settings.llm_base_url:
        settings.llm_base_url = body.base_url
        provider_changed = True

    if body.api_key is not None and body.api_key != settings.llm_api_key:
        settings.llm_api_key = body.api_key
        provider_changed = True

    if body.fallback_provider is not None and body.fallback_provider != settings.llm_fallback_provider:
        settings.llm_fallback_provider = body.fallback_provider
        provider_changed = True

    if (
        body.background_agents_enabled is not None
        and body.background_agents_enabled != settings.llm_background_agents_enabled
    ):
        settings.llm_background_agents_enabled = body.background_agents_enabled
        toggle_changed = True
        logger.info(
            "LLM background-agents toggle: %s",
            "enabled" if body.background_agents_enabled else "DISABLED",
        )

    any_change = provider_changed or toggle_changed

    if provider_changed:
        reset_provider()
        logger.info("LLM configuration updated: provider=%s model=%s", settings.llm_provider, settings.llm_model)

    # Test connection only for provider-shape changes. The toggle doesn't
    # need it — we're just turning a gate on/off.
    ks = get_killswitch()
    reenable_error: str | None = None
    if provider_changed and settings.llm_api_key:
        try:
            from agenttel_server.platform.llm.base import _create_provider

            raw_provider = _create_provider(settings.llm_provider)
            if raw_provider is None:
                raise ValueError(f"Unknown provider: {settings.llm_provider}")
            await raw_provider.complete("You are a test assistant.", "Respond with exactly: OK", max_tokens=10)
            # Test passed — clear killswitch (if active) and reset provider
            if ks.is_disabled:
                await ks.enable()
                logger.info("LLM killswitch re-enabled after config update")
            reset_provider()
        except Exception as exc:
            reenable_error = str(exc)
            logger.warning("LLM config test failed after update: %s", exc)

    # Persist on any change (toggle-only updates included). save_to_db is
    # idempotent; writing the same row twice is harmless.
    if any_change:
        try:
            from agenttel_server.platform.llm.settings_store import get_settings_store
            await get_settings_store().save_to_db()
        except Exception as persist_exc:
            logger.warning("Failed to persist LLM settings to DB: %s", persist_exc)

    data = LLMConfig(
        provider=settings.llm_provider,
        model=settings.llm_model,
        base_url=settings.llm_base_url,
        base_url_set=bool(settings.llm_base_url),
        api_key_set=bool(settings.llm_api_key),
        fallback_provider=settings.llm_fallback_provider,
        background_agents_enabled=settings.llm_background_agents_enabled,
    ).model_dump()
    data["llm_disabled"] = ks.is_disabled
    data["llm_disabled_reason"] = ks.reason
    data["llm_disabled_at"] = ks.disabled_at.isoformat() if ks.disabled_at else None
    if reenable_error:
        data["reenable_error"] = reenable_error
    return {"data": data, "error": None}


# ------------------------------------------------------------------
# LLM connection test
# ------------------------------------------------------------------


@router.post(
    "/llm/test",
    summary="Test LLM connection",
    description="Platform admin only. Send a test prompt to the configured LLM provider and return "
    "latency, model, and success/failure status.",
    response_model=LLMTestResponse,
)
async def test_llm_connection(
    # Sends the install's API key, and a pass turns the LLM back on for everyone.
    _user: UserResponse = Depends(require_platform_admin),
) -> dict:
    if not llm_configured():
        return {
            "data": {"success": False, "error": "No LLM API key configured"},
            "error": None,
        }
    try:
        # Use the RAW provider to bypass killswitch and circuit breaker.
        # This lets us test even when the killswitch is active.
        from agenttel_server.platform.llm.base import _create_provider

        raw_provider = _create_provider(settings.llm_provider)
        if raw_provider is None:
            raise ValueError(f"Unknown provider: {settings.llm_provider}")

        start = time.monotonic()
        response = await raw_provider.complete(
            "You are a test assistant.",
            "Respond with exactly: OK",
            max_tokens=10,
        )
        elapsed_ms = round((time.monotonic() - start) * 1000, 1)

        # If killswitch was active and test passed, re-enable LLM
        from agenttel_server.platform.llm.killswitch import get_killswitch

        ks = get_killswitch()
        if ks.is_disabled:
            await ks.enable()
            reset_provider()
            logger.info("LLM killswitch re-enabled after successful connection test")

        return {
            "data": {
                "success": True,
                "latency_ms": elapsed_ms,
                "provider": settings.llm_provider,
                "model": settings.llm_model,
                "response_preview": str(response.content)[:100],
            },
            "error": None,
        }
    except Exception as exc:
        return {
            "data": {
                "success": False,
                "error": str(exc),
                "provider": settings.llm_provider,
                "model": settings.llm_model,
            },
            "error": None,
        }


# ------------------------------------------------------------------
# Business value configuration
# ------------------------------------------------------------------


class BusinessValueConfig(BaseModel):
    """Per-service business value configuration for impact calculations."""

    services: dict = Field(
        default_factory=dict,
        description="Map of service_name to revenue_per_transaction and cost_per_minute_downtime",
    )


@router.get(
    "/business-value",
    summary="Get business value configuration",
    description="Not built yet: answers 501. Will return per-service business value settings used for impact calculations.",
    response_model=BusinessValueResponse,
)
async def get_business_value() -> dict:
    """Nothing stores these yet (#228), so say so rather than answer with empty settings."""
    raise HTTPException(status_code=501, detail="Business value settings aren't stored yet")


@router.post(
    "/business-value",
    summary="Update business value configuration",
    description="Not built yet: answers 501. Will set per-service business value config (revenue per transaction, cost per minute downtime).",
    response_model=BusinessValueResponse,
)
async def update_business_value(body: BusinessValueConfig) -> dict:
    """It echoed the body back and stored nothing, so the UI said "saved" (#228)."""
    raise HTTPException(status_code=501, detail="Business value settings aren't stored yet")


# ------------------------------------------------------------------
# Display preferences
# ------------------------------------------------------------------


class DisplayPreferences(BaseModel):
    """User display preferences stored per tenant."""

    theme: str = "system"  # "light", "dark", "system"
    density: str = "comfortable"  # "comfortable", "compact"
    timezone: str = "UTC"
    date_format: str = "relative"  # "relative", "absolute", "iso"


@router.get(
    "/preferences",
    summary="Get display preferences",
    description="Not built yet: answers 501. Will return tenant display preferences (theme, density, timezone, date format).",
    response_model=PreferencesResponse,
)
async def get_preferences() -> dict:
    """Nothing stores these yet (#233); the UI keeps theme in the browser."""
    raise HTTPException(status_code=501, detail="Display preferences aren't stored yet")


@router.patch(
    "/preferences",
    summary="Update display preferences",
    description="Not built yet: answers 501. Will partially update display preferences.",
    response_model=PreferencesResponse,
)
async def update_preferences(body: DisplayPreferences) -> dict:
    """It echoed the body back and stored nothing (#233)."""
    raise HTTPException(status_code=501, detail="Display preferences aren't stored yet")
