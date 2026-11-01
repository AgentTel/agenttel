"""Digest email endpoints — send and preview weekly reliability digests.

POST /api/digest/send   — triggers delivery of the weekly digest
GET  /api/digest/preview — returns the digest content for preview
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from html import escape
from time import monotonic

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, field_validator

from agenttel_server.agents.registry import agent_registry
from agenttel_server.api.response_models import DigestPreviewResponse, DigestSendResponse
from agenttel_server.auth.dependencies import require_role
from agenttel_server.auth.models import Role, UserResponse
from agenttel_server.core.health import health_scorer
from agenttel_server.data.storage import storage
from agenttel_server.platform.channel_secrets import (
    ANOTHER_DOMAIN_MESSAGE,
    distinct_addresses,
    is_plain_address,
    names_another_domain,
    tidy_address,
)

logger = logging.getLogger(__name__)

router = APIRouter()

MAX_RECIPIENTS = 50
# Inside a request, and a mail server can stall on each address in turn: past this, the rest aren't
# tried. frontend/nginx.conf has this route's proxy_read_timeout, which must stay above it and the channel being tried.
_TIME_BUDGET_SECONDS = 120.0
_NO_EMAIL_CHANNEL = "No email channel is set up"
_TOOK_TOO_LONG = "Sending took too long"


class DigestSendBody(BaseModel):
    """Request body for triggering a digest email."""

    recipients: list[str] = Field(
        default_factory=list,
        max_length=MAX_RECIPIENTS,
        description=f"Email addresses to send the digest to: at most {MAX_RECIPIENTS}, each one plain address",
    )

    @field_validator("recipients", mode="after")
    @classmethod
    def _plain_addresses(cls, recipients: list[str]) -> list[str]:
        """Each one plain address, each once. The message doesn't repeat what was sent."""
        tidied = [tidy_address(recipient) for recipient in recipients]
        if any(names_another_domain(recipient) for recipient in tidied):
            raise ValueError(f"a recipient's domain: {ANOTHER_DOMAIN_MESSAGE}")
        if not all(is_plain_address(recipient) for recipient in tidied):
            raise ValueError("each recipient must be one plain email address, like team@example.com")
        return distinct_addresses(tidied)


async def _build_digest_content() -> dict:
    """Build digest content by assembling platform data into a summary.

    Returns a dict with ``subject``, ``body_html``, and ``body_text`` keys.
    """
    now = datetime.now(timezone.utc)
    week_ago = now - timedelta(days=7)

    # Gather data
    services = await storage.list_services()
    all_slos = await storage.list_slos()
    active_incidents = await storage.list_incidents(status="active")
    resolved_incidents = await storage.list_incidents(status="resolved")
    agents = agent_registry.list_all()

    # Health scores (best-effort)
    avg_score = 0.0
    try:
        health_scores = await health_scorer.compute_all_scores()
        if health_scores:
            scores_list = list(health_scores.values())
            avg_score = sum(
                hs.overall_score if hasattr(hs, "overall_score") else 0
                for hs in scores_list
            ) / len(scores_list)
    except Exception:
        logger.debug("Failed to compute health scores for digest", exc_info=True)

    if avg_score >= 95:
        grade = "A"
    elif avg_score >= 85:
        grade = "B"
    elif avg_score >= 70:
        grade = "C"
    elif avg_score >= 50:
        grade = "D"
    else:
        grade = "F"

    running_agents = sum(
        1 for a in agents
        if hasattr(a.status, "value") and a.status.value == "running"
    )

    subject = (
        f"AgentTel Weekly Digest - Reliability {grade} ({avg_score:.0f}%) - "
        f"Week of {week_ago.strftime('%b %d')}"
    )

    # Build plain text body
    text_lines = [
        "AgentTel Platform Weekly Digest",
        f"Week of {week_ago.strftime('%Y-%m-%d')} to {now.strftime('%Y-%m-%d')}",
        "",
        f"Reliability Score: {avg_score:.1f}% (Grade {grade})",
        f"Services: {len(services)}",
        f"Active SLOs: {len(all_slos)}",
        f"Active Incidents: {len(active_incidents)}",
        f"Resolved This Week: {len(resolved_incidents)}",
        f"Agents Running: {running_agents}/{len(agents)}",
        "",
        "--- Service Summary ---",
    ]

    for svc in services[:10]:
        svc_slos = [s for s in all_slos if s.service_name == svc.name]
        svc_incidents = [i for i in active_incidents if i.service_name == svc.name]
        text_lines.append(
            f"  {svc.name}: {len(svc_slos)} SLOs, {len(svc_incidents)} active incidents"
        )

    body_text = "\n".join(text_lines)

    # Build HTML body
    html_lines = [
        "<html><body>",
        "<h1>AgentTel Platform Weekly Digest</h1>",
        f"<p>Week of {week_ago.strftime('%Y-%m-%d')} to {now.strftime('%Y-%m-%d')}</p>",
        f"<h2>Reliability: {avg_score:.1f}% (Grade {grade})</h2>",
        "<table border='1' cellpadding='8' cellspacing='0'>",
        "<tr><th>Metric</th><th>Value</th></tr>",
        f"<tr><td>Services</td><td>{len(services)}</td></tr>",
        f"<tr><td>Active SLOs</td><td>{len(all_slos)}</td></tr>",
        f"<tr><td>Active Incidents</td><td>{len(active_incidents)}</td></tr>",
        f"<tr><td>Resolved This Week</td><td>{len(resolved_incidents)}</td></tr>",
        f"<tr><td>Agents Running</td><td>{running_agents}/{len(agents)}</td></tr>",
        "</table>",
        "<h3>Service Summary</h3><ul>",
    ]

    for svc in services[:10]:
        svc_slos = [s for s in all_slos if s.service_name == svc.name]
        svc_incidents = [i for i in active_incidents if i.service_name == svc.name]
        html_lines.append(
            # Service names come from telemetry (OTLP service.name): escape them.
            f"<li><strong>{escape(svc.name)}</strong>: {len(svc_slos)} SLOs, "
            f"{len(svc_incidents)} active incidents</li>"
        )

    html_lines.extend(["</ul>", "</body></html>"])
    body_html = "\n".join(html_lines)

    return {
        "subject": subject,
        "body_html": body_html,
        "body_text": body_text,
    }


def _what_happened(delivered: int, requested: int, not_tried: int, stopped_because: str | None, first_problem: str | None) -> str | None:
    """A plain sentence when not everyone got the digest, with why when it is known and nobody did."""
    if not requested:
        return "No recipients were given, so nothing was sent"
    if not_tried:
        return f"{stopped_because}, so {not_tried} of {requested} recipients weren't tried"
    if delivered == 0 and first_problem:
        return f"Delivered to 0 of {requested} recipients: {first_problem}"
    if delivered < requested:
        return f"Delivered to {delivered} of {requested} recipients"
    return None


@router.post(
    "/send",
    response_model=DigestSendResponse,
    summary="Send weekly digest",
    description="Trigger delivery of the weekly reliability digest to specified recipients. "
    "If no recipients are provided, the digest is generated but not delivered. "
    f"At most {MAX_RECIPIENTS}, each one plain address, or the answer is a 422. Each recipient gets "
    "one copy, through the first email channel that delivers it. ``recipients_count`` counts the "
    "recipients an email reached, and ``status`` is ``sent`` only when there are any: otherwise "
    "``generated``. ``requested_count`` is how many different addresses were asked for. A channel "
    "that fails before any recipient comes up, or times out on two in a row, isn't used again for this "
    "request. When none is left, or the request has run for two minutes, the rest aren't tried: "
    "``not_tried_count`` says how many. The channel being tried when the two minutes end can run past "
    "them. ``message`` is a plain sentence when not everyone got it, "
    "otherwise null. Admins only: it mails the addresses given through the channels the admin set up.",
)
async def send_digest(
    body: DigestSendBody | None = None, _user: UserResponse = Depends(require_role(Role.ADMIN)),
) -> dict:
    recipients = body.recipients if body and body.recipients else []
    content = await _build_digest_content()

    delivered_count = 0
    not_tried_count = 0
    stopped_because: str | None = None
    first_problem: str | None = None
    if recipients:
        from agenttel_server.core.notifications import GivenUp, notification_service

        given_up = GivenUp(deadline=monotonic() + _TIME_BUDGET_SECONDS)  # one dead mail server costs one wait
        for position, recipient in enumerate(recipients):
            if given_up.channels and not await notification_service.has_channel_left("email", given_up):
                stopped_because = given_up.reason or _TOOK_TOO_LONG
            elif given_up.out_of_time():
                stopped_because = _TOOK_TOO_LONG
            if stopped_because:
                not_tried_count = len(recipients) - position
                break
            try:
                record = await notification_service.send(
                    channel_type="email",
                    recipient=recipient,
                    subject=content["subject"],
                    body=content["body_text"],
                    once=True,
                    given_up=given_up,
                )
            except Exception as exc:  # the rest still go. Only the type: a mail error can quote a login
                logger.warning("Failed to deliver the digest to a recipient: %s", type(exc).__name__)
                continue
            # With no email channel the record is the inbox's, as sent: no email went anywhere.
            if record.channel_type == "email" and record.status == "sent":
                delivered_count += 1
            else:
                first_problem = first_problem or (record.error if record.channel_type == "email" else _NO_EMAIL_CHANNEL)

    return {
        "data": {
            "status": "sent" if delivered_count > 0 else "generated",
            "recipients_count": delivered_count,
            "requested_count": len(recipients),
            "not_tried_count": not_tried_count,
            "message": _what_happened(delivered_count, len(recipients), not_tried_count, stopped_because, first_problem),
            "subject": content["subject"],
        },
        "error": None,
    }


@router.get(
    "/preview",
    response_model=DigestPreviewResponse,
    summary="Preview weekly digest",
    description="Return the digest content (subject, HTML body, plain text body) "
    "for preview without sending.",
)
async def preview_digest() -> dict:
    content = await _build_digest_content()
    return {
        "data": content,
        "error": None,
    }
