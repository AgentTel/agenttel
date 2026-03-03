"""Approval workflow — queues and resolves human approvals (SQLite-backed)."""

from __future__ import annotations

import logging
from datetime import datetime

from ulid import ULID

from app.data.storage import storage
from app.models.approval import ApprovalDecision, ApprovalRequest, ApprovalStatus

logger = logging.getLogger(__name__)


class ApprovalWorkflow:
    """Routes actions requiring approval to humans.  Backed by SQLite."""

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
        request.resolved_at = datetime.utcnow()
        request.resolved_by = decision.decided_by
        await storage.save_approval(request)

        logger.info(
            "Approval %s %s by %s",
            request_id,
            request.status.value,
            decision.decided_by,
        )
        return request

    async def list_pending(self) -> list[ApprovalRequest]:
        return await storage.list_approvals(status="pending")

    async def list_all(self) -> list[ApprovalRequest]:
        return await storage.list_approvals()


# Singleton
approval_workflow = ApprovalWorkflow()
