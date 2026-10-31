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

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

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
    require_role,
)
from agenttel_server.auth.models import Role, UserResponse
from agenttel_server.config import settings
from agenttel_server.llm.base import KNOWN_PROVIDERS, llm_configured, reset_provider
from agenttel_server.platform.llm.base_url import (
    base_url_setting,
    clean_base_url,
    provider_base_url,
    settle_base_urls_for,
    without_userinfo,
)
from agenttel_server.platform.llm.killswitch import get_killswitch
from agenttel_server.platform.llm.resilience import classify_llm_error, llm_error_summary
from agenttel_server.platform.llm.status import llm_status
from agenttel_server.platform.llm.usage_tracker import note_llm_success

logger = logging.getLogger(__name__)

router = APIRouter()

_MAX_LLM_TEXT = 200  # longer than any provider or model name
_LLM_TEXT_FIELDS = ("provider", "model", "fallback_provider")
_MAX_API_KEY = 4096  # longer than any provider's key, gateway tokens included
_MASKED_KEY = re.compile(r"…|\.{3}|\*{3}")  # what a screen or a provider's error shows of a key


def _trimmed(value: str | None) -> str | None:
    return None if value is None else value.strip()


def _can_be_a_key(key: str) -> bool:
    """Plain ASCII of a reasonable length, not what a screen shows of a key. Header values can't hold anything else."""
    return len(key) <= _MAX_API_KEY and key.isascii() and key.isprintable() and _MASKED_KEY.search(key) is None


class LLMConfig(BaseModel):
    """LLM configuration visible to the frontend."""

    provider: str
    model: str
    # The current provider's server; '' = its own. A gateway can take its key in
    # the path or query, so only the platform admin reads it (_shown_base_url). A provider
    # that reads none, such as gemini, has none.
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


@router.get(
    "/llm",
    summary="Get LLM configuration",
    description="Returns current LLM provider, model, whether an API key is configured, "
    "killswitch status, and `status`: whether agents use the model (`on`), run on rules "
    "(`rules`, no key) or are paused after a provider failure (`paused`, with a reason "
    "code, a plain message and when the next try is). `base_url` is only for the platform "
    "admin, and never holds a user name or password: it is null for anyone else, since a gateway "
    "can take its key in the path or query, and `base_url_set` says whether one is saved. In a "
    "read-only demo it is null unless auth is on and the caller is the platform admin. Read from "
    "memory: no provider call.",
    response_model=LLMConfigResponse,
)
async def get_llm_config(user: UserResponse = Depends(get_current_user)) -> dict:
    return {"data": _llm_config_data(user), "error": None}


def _same_server(url: str, current: str) -> bool:
    """Whether a cleaned ``url`` is ``current``. An older value wasn't cleaned, and a screen shows it without any login."""
    if url == current:
        return True
    shown = without_userinfo(current)
    if shown is None:  # it can't be read, but a provider's client still gets it
        return False
    try:
        return clean_base_url(shown) == url
    except ValueError:
        return False


def _moves_the_saved_key(provider: str | None, base_url: str | None, fallback_provider: str | None, api_key: str | None) -> bool:
    """A request that changes where the saved key goes and doesn't type a key.

    The key was chosen for where it goes now: a change of provider or of the URL in use would
    send it elsewhere, starting with the save's own connection test, and a new fallback would
    send it to the fallback's server the first time the provider fails. Clearing a fallback sends
    it nowhere new. A key typed in the same request is the deliberate act, even one equal to the
    saved key, and a blank one unsets it, so it goes nowhere. With no key stored there is nothing to protect.
    """
    if not settings.llm_api_key or api_key is not None:
        return False
    if provider is not None and provider != settings.llm_provider:
        return True
    if fallback_provider and fallback_provider != settings.llm_fallback_provider:
        return True
    return base_url is not None and not _same_server(base_url, provider_base_url(settings.llm_provider))


def _refused(code: str, field: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=422, content={
        "data": None,
        "error": {"code": code, "message": message, "field": field},
        "detail": message,
    })


def _shown_base_url(user: UserResponse) -> str | None:
    """The platform admin reads the base_url without any login in it; anyone else None.

    It is one setting for the whole install, and a gateway can take its key in the path
    or query, so a tenant's admin doesn't read it. In a read-only demo only a platform
    admin who really signed in reads it: with auth off, every anonymous visitor is the
    default admin.
    """
    if not is_platform_admin(user) or (settings.read_only_demo and not settings.auth_enabled):
        return None
    return without_userinfo(provider_base_url(settings.llm_provider))


def _llm_config_data(user: UserResponse) -> dict:
    """The LLM settings plus the killswitch and the status. Memory only: no provider call."""
    data = LLMConfig(
        provider=settings.llm_provider,
        model=settings.llm_model,
        base_url=_shown_base_url(user),
        base_url_set=bool(provider_base_url(settings.llm_provider)),
        api_key_set=bool(settings.llm_api_key),
        fallback_provider=settings.llm_fallback_provider,
        background_agents_enabled=settings.llm_background_agents_enabled,
    ).model_dump()
    # status() has no side effects; is_disabled would consume the cooldown probe.
    killswitch = get_killswitch().status()
    data["llm_disabled"] = killswitch["disabled"]
    data["llm_disabled_reason"] = killswitch["reason"]  # the plain sentence, never the provider's text
    data["llm_disabled_at"] = killswitch["disabled_at"]
    data["status"] = llm_status().model_dump(mode="json")
    return data


@router.put(
    "/llm",
    summary="Update LLM configuration",
    description="Platform admin only: the settings are the whole install's. "
    "Update LLM provider, model, base URL, or API key. Changes take effect immediately. "
    "If the LLM killswitch was active and the new config passes a health check, "
    "the killswitch is automatically re-enabled. A base_url is the current provider's: a request "
    "that changes the provider and doesn't name one clears the saved one, so a new key can't follow it, "
    "and what the environment set for another provider stays, as it would after a restart. With no key "
    "left after a change of provider, the row won't be read at a restart, so the new provider's URL is the "
    "environment's too, for a key typed in a later request; one typed with the change goes to the vendor "
    "unless the request names base_url. Only a change of provider settles memory this way: unsetting the "
    "key, or naming a URL with no key saved, leaves that URL in memory until a restart. A request that "
    "changes where the saved key goes, by clearing the URL in use, "
    "giving it a different value, changing the provider or naming a different fallback_provider, must "
    "type the key too, even the same key, or it is a 422 `invalid_llm_setting` on `api_key` that changes "
    "nothing and runs no connection test. With no key saved nothing is moved, so it goes ahead, but a "
    "restart before the first key loses what was set, a fallback_provider included. "
    "A base_url for a provider that reads none (gemini) is a 422 `invalid_base_url`, as is one "
    "that doesn't parse, has no host, "
    "holds a user name or password or a fragment, has a query that gives a key twice, a port out of "
    "range, or a non-ASCII host, a space or a backslash in its host is a 422 `invalid_base_url`. A "
    "provider, model or fallback_provider over 200 characters or holding a control character, a "
    "provider or fallback_provider that isn't anthropic, openai or gemini (fallback_provider may also "
    "be empty), or an api_key that holds a control character or non-ASCII text, is a masked key or is "
    "over 4096 characters, is a 422 `invalid_llm_setting`, and nothing is changed. All of them are "
    "trimmed first, and a blank key unsets the key.",
    response_model=LLMConfigResponse,
)
async def update_llm_config(
    body: LLMConfigUpdate,
    # The install's settings, and a base URL decides where its API key is sent.
    user: UserResponse = Depends(require_platform_admin),
) -> dict:
    # Checked before anything is assigned: these are shown to everyone, and one that
    # can't be rendered would make GET /llm a 500 for all of them.
    # What a paste leaves around a value isn't part of it, and a blank key is no key.
    provider, model, fallback_provider = _trimmed(body.provider), _trimmed(body.model), _trimmed(body.fallback_provider)
    api_key = _trimmed(body.api_key)
    for field, value in zip(_LLM_TEXT_FIELDS, (provider, model, fallback_provider), strict=True):
        if value is not None and not (len(value) <= _MAX_LLM_TEXT and value.isprintable()):
            return _refused("invalid_llm_setting", field, f"{field} must be plain text")
    if api_key and not _can_be_a_key(api_key):
        return _refused(
            "invalid_llm_setting", "api_key", f"api_key must be the key itself: plain text, not a masked key, at most {_MAX_API_KEY} characters",
        )
    if provider is not None and provider not in KNOWN_PROVIDERS:
        return _refused("invalid_llm_setting", "provider", "provider must be one of anthropic, openai or gemini")
    if fallback_provider and fallback_provider not in KNOWN_PROVIDERS:
        return _refused(
            "invalid_llm_setting", "fallback_provider", "fallback_provider must be empty or one of anthropic, openai or gemini",
        )
    base_url = body.base_url
    if base_url is not None:
        try:
            base_url = clean_base_url(base_url)
        except ValueError as exc:
            return _refused("invalid_base_url", "base_url", str(exc))
    if base_url and not base_url_setting(provider if provider is not None else settings.llm_provider):
        return _refused("invalid_base_url", "base_url", "this provider reads no base URL")
    if _moves_the_saved_key(provider, base_url, fallback_provider, api_key):
        return _refused(
            "invalid_llm_setting", "api_key", "This changes where the saved API key goes: type the key in the same request",
        )

    # Track what changed so we can (a) decide whether to run the connection
    # test (only needed when provider/model/key changed) and (b) persist to
    # DB regardless. The background-agents toggle is cheap and must take
    # effect immediately even without an API key configured.
    provider_changed = False
    toggle_changed = False

    if provider is not None and provider != settings.llm_provider:
        settings.llm_provider = provider
        provider_changed = True
        # A URL was chosen for the key it had. A new provider's key follows it only if this
        # request names it, and the old one mustn't wait for a fallback or a switch back.
        # The environment's stays: load_from_db keeps the same rule for what a row holds, and
        # doesn't read a row with no key.
        settle_base_urls_for(provider, row_is_read=bool(settings.llm_api_key if api_key is None else api_key))

    if model is not None and model != settings.llm_model:
        settings.llm_model = model
        provider_changed = True

    if base_url is not None and base_url != provider_base_url(settings.llm_provider):
        setattr(settings, base_url_setting(settings.llm_provider), base_url)
        provider_changed = True

    if api_key is not None and api_key != settings.llm_api_key:
        settings.llm_api_key = api_key
        provider_changed = True

    if fallback_provider is not None and fallback_provider != settings.llm_fallback_provider:
        settings.llm_fallback_provider = fallback_provider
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
                reenable_error = f"Unknown provider: {settings.llm_provider}"
            else:
                await raw_provider.complete("You are a test assistant.", "Respond with exactly: OK", max_tokens=10)
                note_llm_success()
                # Test passed — clear killswitch (if active) and reset provider
                if ks.status()["disabled"]:
                    logger.info("LLM killswitch re-enabled after config update")
                await ks.enable()  # a no-op when nothing failed
                reset_provider()
        except Exception as exc:
            # The response gets a plain sentence, and the log the error's type and status.
            _, reenable_error = classify_llm_error(exc)
            logger.warning("LLM config test failed after update: %s", llm_error_summary(exc))

    # Persist on any change (toggle-only updates included). save_to_db is
    # idempotent; writing the same row twice is harmless.
    if any_change:
        try:
            from agenttel_server.platform.llm.settings_store import get_settings_store
            await get_settings_store().save_to_db()
        except Exception as persist_exc:
            # Only the type: a database error can quote the value it couldn't encode.
            logger.warning("Failed to persist LLM settings to DB: %s", type(persist_exc).__name__)

    data = _llm_config_data(user)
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
        message = "No LLM API key configured"
        return {
            "data": {"success": False, "error": message, "message": message, "reason": None},
            "error": None,
        }
    try:
        # Use the RAW provider to bypass killswitch and circuit breaker.
        # This lets us test even when the killswitch is active.
        from agenttel_server.platform.llm.base import _create_provider

        raw_provider = _create_provider(settings.llm_provider)
        if raw_provider is None:
            message = f"Unknown provider: {settings.llm_provider}"
            return {
                "data": {"success": False, "error": message, "message": message, "reason": None,
                         "provider": settings.llm_provider, "model": settings.llm_model},
                "error": None,
            }

        start = time.monotonic()
        response = await raw_provider.complete(
            "You are a test assistant.",
            "Respond with exactly: OK",
            max_tokens=10,
        )
        elapsed_ms = round((time.monotonic() - start) * 1000, 1)
        note_llm_success()

        # The test passed: clear the killswitch (also a cooldown probe still in
        # flight; a no-op when nothing failed) and rebuild the provider if it was off.
        ks = get_killswitch()
        was_disabled = ks.status()["disabled"]
        await ks.enable()
        if was_disabled:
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
        # The provider's own text goes nowhere: it can echo the key and request
        # details, and the UI shows this answer as it is.
        logger.warning("LLM connection test failed: %s", llm_error_summary(exc))
        reason, message = classify_llm_error(exc)
        return {
            "data": {
                "success": False,
                "error": message,  # kept for older clients; the same plain sentence
                "message": message,
                "reason": reason,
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
    dependencies=[Depends(require_role(Role.ADMIN))],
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
    dependencies=[Depends(require_role(Role.ADMIN))],
)
async def update_preferences(body: DisplayPreferences) -> dict:
    """It echoed the body back and stored nothing (#233)."""
    raise HTTPException(status_code=501, detail="Display preferences aren't stored yet")
