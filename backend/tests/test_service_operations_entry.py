"""A service's operations say which of them an SLO can be set on, by the SLO agent's own rule.

    SERVER, CONSUMER, or a kind discovery didn't record ──▶ is_entry True: requests come in here
    CLIENT, PRODUCER (calls out), INTERNAL (inner work) ──▶ is_entry False

The SLO agent proposes only for operations whose kind isn't one of ``NON_ENTRY_SPAN_KINDS``
(``Operation.is_entry``). Create SLO offers the operations the API marks is_entry, so it offers
the same ones, never a call out or a database query.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from httpx import AsyncClient

from agenttel_server.data.storage import storage
from agenttel_server.models.service import NON_ENTRY_SPAN_KINDS, Operation, Service

KINDS = {
    "GET /orders": "SERVER",
    "orders.created process": "CONSUMER",
    "GET /legacy": "",
    "POST /v1/charges": "CLIENT",
    "orders.created publish": "PRODUCER",
    "SELECT orders": "CLIENT",
    "render invoice": "INTERNAL",
}


async def test_operations_say_which_can_have_an_slo(client: AsyncClient, memory_telemetry_store):
    service = f"svc-{uuid.uuid4().hex[:8]}"
    now = datetime.now(timezone.utc)
    await storage.save_service(Service(name=service, first_seen=now, last_seen=now))
    for name, kind in KINDS.items():
        await storage.save_operation(Operation(name=name, service_name=service, span_kind=kind, last_seen=now))

    response = await client.get(f"/api/services/{service}")

    assert response.status_code == 200
    is_entry = {op["name"]: op["is_entry"] for op in response.json()["data"]["operations"]}
    assert is_entry == {
        "GET /orders": True,
        "orders.created process": True,
        "GET /legacy": True,
        "POST /v1/charges": False,
        "orders.created publish": False,
        "SELECT orders": False,
        "render invoice": False,
    }
    # The SLO agent's filter on the operations it proposes for, applied to the same kinds.
    assert is_entry == {name: kind not in NON_ENTRY_SPAN_KINDS for name, kind in KINDS.items()}
