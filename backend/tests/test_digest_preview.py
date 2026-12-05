"""The digest preview is HTML built from telemetry, so service names are escaped.

A service name is whatever a span's ``service.name`` says, so anyone holding an
ingest key chooses it. The Settings → Digest preview renders the HTML for an admin.
"""

from __future__ import annotations

from datetime import datetime, timezone

from agenttel_server.data.storage import storage
from agenttel_server.models.service import Service

HOSTILE = '<img src=x onerror="alert(document.cookie)">'


async def test_a_service_name_cant_inject_html(client):
    now = datetime.now(timezone.utc)
    await storage.save_service(Service(name=HOSTILE, first_seen=now, last_seen=now))

    preview = (await client.get("/api/digest/preview")).json()["data"]

    assert HOSTILE not in preview["body_html"]
    assert "&lt;img src=x onerror=&quot;alert(document.cookie)&quot;&gt;" in preview["body_html"]
    assert HOSTILE in preview["body_text"]  # plain text stays as sent


async def test_the_digest_names_the_product_as_the_app_does(client):
    preview = (await client.get("/api/digest/preview")).json()["data"]

    assert preview["body_text"].splitlines()[0] == "AgentTel Weekly Digest"
    assert "<h1>AgentTel Weekly Digest</h1>" in preview["body_html"]
    assert "AgentTel Platform" not in preview["body_text"] + preview["body_html"]
