"""SLO agent actions, run by the platform action gate (platform/actions.py)."""

from __future__ import annotations

import logging

from ulid import ULID

from agenttel_server.models.capabilities import ToolCallContext
from agenttel_server.models.slo import SloDefinition, SloType, slo_subject
from agenttel_server.platform.actions import register_action_handler
from agenttel_server.platform.approval import FREEZE_CLOSED_SLO_CHANGED, close_freeze_requests
from agenttel_server.platform.gate_scope import gate_only
from agenttel_server.platform.slo.definition import (
    SloDefinitionError,
    check_definition,
    check_editable,
    with_definition,
)

logger = logging.getLogger(__name__)


@gate_only
async def create_slo(params: dict, context: ToolCallContext, service: str) -> dict:
    from agenttel_server.data.storage import storage

    slo_type = params.get("slo_type", "availability")
    slo_name = params.get("slo_name") or f"{service}-{slo_type}"
    objective = params.get("objective")
    try:
        check_definition(
            SloType(slo_type), float(params.get("target", 0.999)), objective,
            new=True, operation_name=params.get("operation_name"),
        )
        slo = with_definition(SloDefinition(
            id=str(ULID()),  # server-assigned, like POST /api/slos
            name=slo_name,
            service_name=service,
            operation_name=params.get("operation_name"),
            slo_type=SloType(slo_type),
            target=float(params.get("target", 0.999)),
            created_by="slo-agent",
        ), objective=objective)
        # What a person removed comes back through POST /api/slos (the SLOs page), not here: the
        # tool refuses up front, and this stops a request approved just as the SLO was removed.
        subject = slo_subject(service, slo.operation_name, slo.slo_type.value)
        if any(removed.subject == subject for removed in await storage.list_removed_slos()):
            logger.info("Not creating the %s SLO on %s: a person removed it", slo.slo_type.value, service)
            return {"success": False, "message": f"This SLO on {service} was removed, so the SLO agent doesn't create it again"}
        await storage.save_slo(slo)
        return {"success": True, "message": f"Created SLO: {slo_name} ({slo.statement})", "slo_id": slo.id}
    except SloDefinitionError as refused:
        return {"success": False, "message": str(refused)}
    except Exception:
        logger.exception("Creating an SLO failed")
        return {"success": False, "message": "Couldn't create the SLO"}


@gate_only
async def adjust_slo_target(params: dict, context: ToolCallContext, service: str) -> dict:
    """Set an SLO's target. The details carry the target before and after, which the
    gate's audit row keeps (the Report's target_changed note reads them)."""
    from agenttel_server.data.storage import storage

    slo_id = params.get("slo_id", "")
    new_target = params.get("new_target", 0)
    objective = params.get("objective")
    try:
        current = await storage.get_slo(slo_id)
        if current is None:
            removed = await storage.get_removed_slo(slo_id)
            if removed is not None:
                return {"success": False, "message": f"SLO {removed.name} was removed, so its target can't change"}
            return {"success": False, "message": f"SLO {slo_id} not found"}
        check_editable(current)
        check_definition(current.slo_type, float(new_target), objective)
        fields = {"target": new_target, **({"latency_objective": objective} if objective is not None else {})}
        updated = await storage.update_slo(slo_id, fields)
    except SloDefinitionError as refused:
        return {"success": False, "message": str(refused)}
    except Exception:
        logger.exception("Adjusting an SLO failed")
        return {"success": False, "message": "Couldn't change the SLO's target"}
    if updated is None:
        return {"success": False, "message": f"SLO {slo_id} not found"}
    await close_freeze_requests([updated.service_name], FREEZE_CLOSED_SLO_CHANGED)
    return {
        "success": True,
        "message": f"Adjusted SLO to {updated.statement}",
        "details": {
            "slo_id": slo_id, "previous_target": current.target, "new_target": updated.target,
            **(
                {"previous_objective": current.objective, "new_objective": updated.objective}
                if updated.objective != current.objective and objective is not None else {}
            ),
        },
    }


# What an approved request needs to run: without its type and target, a new SLO would take defaults
# the request never named.
register_action_handler("create_slo", create_slo, needs=("service", "slo_type", "target"))
register_action_handler("adjust_slo_target", adjust_slo_target, needs=("slo_id", "new_target"))
