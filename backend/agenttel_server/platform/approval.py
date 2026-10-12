"""Approval workflow — queues and resolves human approvals."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from ulid import ULID

from agenttel_server.data.storage import storage
from agenttel_server.models.approval import ApprovalDecision, ApprovalRequest, ApprovalStatus
from agenttel_server.platform.notifications import notification_service
from agenttel_server.ws.events import event_bus

logger = logging.getLogger(__name__)


class ApprovalWorkflow:
    """Routes actions requiring approval to humans."""

    async def create_request(
        self,
        agent_id: str,
        action_id: str,
        action_type: str,
        description: str,
        reasoning: str,
        risk_level: str = "medium",
    ) -> ApprovalRequest:
        request = ApprovalRequest(
            id=str(ULID()),
            agent_id=agent_id,
            action_id=action_id,
            action_type=action_type,
            description=description,
            reasoning=reasoning,
            risk_level=risk_level,
        )
        await storage.save_approval(request)
        logger.info("Approval request %s created for %s", request.id, action_type)
        event_data = {
            "approval_id": request.id,
            "action_type": action_type,
            "description": description,
            "risk_level": risk_level,
        }
        await event_bus.publish(
            "approval_created",
            event_data,
            agent_id=agent_id,
        )
        # Also publish as approval_requested for frontend query invalidation
        await event_bus.publish(
            "approval_requested",
            event_data,
            agent_id=agent_id,
        )

        # Notify about the new approval request
        await notification_service.send(
            channel_type="in_app",
            recipient="approvers",
            subject=f"Approval needed: {action_type} [{risk_level}]",
            body=(
                f"Agent {agent_id} requests approval for '{action_type}': "
                f"{description}. Risk level: {risk_level}."
            ),
        )

        return request

    async def resolve(
        self, request_id: str, decision: ApprovalDecision
    ) -> ApprovalRequest | None:
        request = await storage.get_approval(request_id)
        if request is None:
            return None

        request.status = (
            ApprovalStatus.APPROVED if decision.approved else ApprovalStatus.REJECTED
        )
        request.resolved_at = datetime.now(timezone.utc)
        request.resolved_by = decision.decided_by
        await storage.save_approval(request)

        logger.info(
            "Approval %s %s by %s",
            request_id,
            request.status.value,
            decision.decided_by,
        )
        await event_bus.publish(
            "approval_resolved",
            {
                "approval_id": request_id,
                "status": request.status.value,
                "decided_by": decision.decided_by,
                "action_type": request.action_type,
            },
            agent_id=request.agent_id,
        )
        return request

    async def list_pending(self) -> list[ApprovalRequest]:
        return await storage.list_approvals(status="pending")

    async def list_all(self) -> list[ApprovalRequest]:
        return await storage.list_approvals()


# Singleton
approval_workflow = ApprovalWorkflow()
