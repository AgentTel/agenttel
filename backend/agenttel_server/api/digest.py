"""Digest email endpoints — send and preview weekly reliability digests.

POST /api/digest/send   — triggers delivery of the weekly digest
GET  /api/digest/preview — returns the digest content for preview
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from html import escape

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from agenttel_server.agents.registry import agent_registry
from agenttel_server.api.response_models import DigestPreviewResponse, DigestSendResponse
from agenttel_server.auth.dependencies import require_role
from agenttel_server.auth.models import Role, UserResponse
from agenttel_server.core.health import health_scorer
from agenttel_server.data.storage import storage

logger = logging.getLogger(__name__)

router = APIRouter()


class DigestSendBody(BaseModel):
    """Request body for triggering a digest email."""

    recipients: list[str] = Field(
        default_factory=list,
        description="Email addresses to send the digest to",
    )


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


@router.post(
    "/send",
    response_model=DigestSendResponse,
    summary="Send weekly digest",
    description="Trigger delivery of the weekly reliability digest to specified recipients. "
    "If no recipients are provided, the digest is generated but not delivered. "
    "``recipients_count`` counts the recipients it was delivered to. Admins only: it mails "
    "the addresses given through the channels the admin set up.",
)
async def send_digest(
    body: DigestSendBody | None = None, _user: UserResponse = Depends(require_role(Role.ADMIN)),
) -> dict:
    recipients = body.recipients if body and body.recipients else []
    content = await _build_digest_content()

    # If notification service is available, attempt delivery
    delivered_count = 0
    if recipients:
        try:
            from agenttel_server.core.notifications import notification_service

            for recipient in recipients:
                record = await notification_service.send(
                    channel_type="email",
                    recipient=recipient,
                    subject=content["subject"],
                    body=content["body_text"],
                )
                if record.status == "sent":
                    delivered_count += 1
        except Exception:
            logger.warning("Failed to deliver digest to some recipients", exc_info=True)

    return {
        "data": {
            "status": "sent" if delivered_count > 0 else "generated",
            "recipients_count": delivered_count,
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
