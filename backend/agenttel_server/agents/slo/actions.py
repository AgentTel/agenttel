"""SLO agent actions, run by the platform action gate (platform/actions.py)."""

from __future__ import annotations

import logging

from ulid import ULID

from agenttel_server.models.capabilities import ToolCallContext
from agenttel_server.models.slo import SloDefinition, SloType, slo_subject
from agenttel_server.platform.actions import register_action_handler
from agenttel_server.platform.slo.definition import SloDefinitionError, check_definition

logger = logging.getLogger(__name__)


async def create_slo(params: dict, context: ToolCallContext, service: str) -> dict:
    from agenttel_server.data.storage import storage

    slo_type = params.get("slo_type", "availability")
    slo_name = params.get("slo_name") or f"{service}-{slo_type}"
    try:
        check_definition(
            SloType(slo_type), float(params.get("target", 0.999)), new=True, operation_name=params.get("operation_name"),
        )
        slo = SloDefinition(
            id=str(ULID()),  # server-assigned, like POST /api/slos
            name=slo_name,
            service_name=service,
            operation_name=params.get("operation_name"),
            slo_type=SloType(slo_type),
            target=float(params.get("target", 0.999)),
            created_by="slo-agent",
        )
        # What a person removed comes back through POST /api/slos (the SLOs page), not here: the
        # tool refuses up front, and this stops a request approved just as the SLO was removed.
        subject = slo_subject(service, slo.operation_name, slo.slo_type.value)
        if any(removed.subject == subject for removed in await storage.list_removed_slos()):
            logger.info("Not creating the %s SLO on %s: a person removed it", slo.slo_type.value, service)
            return {"success": False, "message": f"This SLO on {service} was removed, so the SLO agent doesn't create it again"}
        await storage.save_slo(slo)
        return {"success": True, "message": f"Created SLO: {slo_name} (target {slo.target})", "slo_id": slo.id}
    except SloDefinitionError as refused:
        return {"success": False, "message": str(refused)}
    except Exception:
        logger.exception("Creating an SLO failed")
        return {"success": False, "message": "Couldn't create the SLO"}


async def adjust_slo_target(params: dict, context: ToolCallContext, service: str) -> dict:
    """Set an SLO's target. The details carry the target before and after, which the
    gate's audit row keeps (the Report's target_changed note reads them)."""
    from agenttel_server.data.storage import storage

    slo_id = params.get("slo_id", "")
    new_target = params.get("new_target", 0)
    try:
        current = await storage.get_slo(slo_id)
        if current is None:
            removed = await storage.get_removed_slo(slo_id)
            if removed is not None:
                return {"success": False, "message": f"SLO {removed.name} was removed, so its target can't change"}
            return {"success": False, "message": f"SLO {slo_id} not found"}
        check_definition(current.slo_type, float(new_target))
        updated = await storage.update_slo(slo_id, {"target": new_target})
    except SloDefinitionError as refused:
        return {"success": False, "message": str(refused)}
    except Exception:
        logger.exception("Adjusting an SLO failed")
        return {"success": False, "message": "Couldn't change the SLO's target"}
    if updated is None:
        return {"success": False, "message": f"SLO {slo_id} not found"}
    return {
        "success": True,
        "message": f"Adjusted SLO target to {new_target}",
        "details": {"slo_id": slo_id, "previous_target": current.target, "new_target": updated.target},
    }


register_action_handler("create_slo", create_slo)
register_action_handler("adjust_slo_target", adjust_slo_target)
