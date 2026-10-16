"""SLO agent actions, run by the platform action gate (platform/actions.py)."""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

from agenttel_server.models.capabilities import ToolCallContext
from agenttel_server.platform.actions import register_action_handler


async def create_slo(params: dict, context: ToolCallContext, service: str) -> dict:
    from agenttel_server.data.storage import storage

    slo_name = params.get("slo_name", "")
    target = params.get("target", 0.999)
    slo_type = params.get("slo_type", "availability")
    try:
        await storage.save_slo({
            "id": str(uuid4()),
            "name": slo_name,
            "service": service,
            "target": target,
            "slo_type": slo_type,
            "created_at": datetime.now(timezone.utc).isoformat(),
        })
        return {"success": True, "message": f"Created SLO: {slo_name} (target {target})"}
    except Exception as exc:
        return {"success": False, "message": f"Failed to create SLO: {exc}"}


async def adjust_slo_target(params: dict, context: ToolCallContext, service: str) -> dict:
    from agenttel_server.data.storage import storage

    slo_id = params.get("slo_id", "")
    new_target = params.get("new_target", 0)
    try:
        await storage.update_slo(slo_id, {"target": new_target})
        return {"success": True, "message": f"Adjusted SLO target to {new_target}"}
    except Exception as exc:
        return {"success": False, "message": f"Failed to adjust SLO: {exc}"}


register_action_handler("create_slo", create_slo)
register_action_handler("adjust_slo_target", adjust_slo_target)
