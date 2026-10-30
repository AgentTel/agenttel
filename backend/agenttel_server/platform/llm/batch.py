"""Anthropic Batch API for non-urgent LLM analysis.

Routes periodic/non-urgent analysis (daily reports, trend detection,
baseline computation) through Anthropic's Message Batches API at 50%
cost discount.  Results are processed asynchronously.

Usage::

    from agenttel_server.platform.llm.batch import batch_analyzer

    # Submit a batch request
    request_id = await batch_analyzer.submit(
        agent_id="slo-agent",
        system_prompt="...",
        data={"services": [...]},
        question="Generate weekly SLO report",
    )

    # Check/retrieve results later
    result = await batch_analyzer.get_result(request_id)
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

logger = logging.getLogger(__name__)


@dataclass
class BatchRequest:
    """A pending batch LLM request."""

    id: str
    agent_id: str
    system_prompt: str
    data: dict
    question: str
    submitted_at: str
    status: str = "pending"  # pending | processing | completed | failed
    result: str | None = None
    completed_at: str | None = None


class BatchAnalyzer:
    """Manages batch LLM requests for non-urgent analysis.

    In-memory queue for MVP — production would use Anthropic's
    Message Batches API endpoint.
    """

    def __init__(self) -> None:
        self._requests: dict[str, BatchRequest] = {}

    async def submit(
        self,
        agent_id: str,
        system_prompt: str,
        data: dict,
        question: str,
    ) -> str:
        """Submit a non-urgent analysis request for batch processing.

        Returns a request ID that can be used to retrieve results later.
        """
        request_id = str(uuid.uuid4())
        self._requests[request_id] = BatchRequest(
            id=request_id,
            agent_id=agent_id,
            system_prompt=system_prompt,
            data=data,
            question=question,
            submitted_at=datetime.now(timezone.utc).isoformat(),
        )
        logger.info(
            "Batch request %s submitted for agent %s", request_id, agent_id
        )
        return request_id

    async def process_pending(self) -> int:
        """Process all pending batch requests using the LLM provider.

        Returns the number of requests processed. Called periodically
        by the scheduler or a background task.
        """
        from agenttel_server.platform.llm.base import get_provider
        from agenttel_server.platform.llm.resilience import classify_llm_error, llm_error_summary

        pending = [r for r in self._requests.values() if r.status == "pending"]
        if not pending:
            return 0

        llm = get_provider()
        processed = 0

        for request in pending:
            request.status = "processing"
            try:
                response = await llm.analyze(
                    system_prompt=request.system_prompt,
                    data=request.data,
                    question=request.question,
                )
                request.result = response.content
                request.status = "completed"
                request.completed_at = datetime.now(timezone.utc).isoformat()
                processed += 1
                logger.info("Batch request %s completed", request.id)
            except Exception as exc:
                request.status = "failed"
                # The sentence for whoever reads the result, the type and status for the log.
                _, request.result = classify_llm_error(exc)
                logger.warning(
                    "Batch request %s failed: %s", request.id, llm_error_summary(exc.__cause__ or exc.__context__ or exc)
                )

        return processed

    async def get_result(self, request_id: str) -> BatchRequest | None:
        """Retrieve a batch request and its result."""
        return self._requests.get(request_id)

    def list_requests(
        self, agent_id: str | None = None, status: str | None = None
    ) -> list[BatchRequest]:
        """List batch requests, optionally filtered by agent or status."""
        results = list(self._requests.values())
        if agent_id:
            results = [r for r in results if r.agent_id == agent_id]
        if status:
            results = [r for r in results if r.status == status]
        return results

    def cleanup(self, max_completed: int = 100) -> int:
        """Remove old completed/failed requests to prevent memory growth."""
        completed = [
            r for r in self._requests.values()
            if r.status in ("completed", "failed")
        ]
        if len(completed) <= max_completed:
            return 0
        # Sort by completion time and remove oldest
        completed.sort(key=lambda r: r.completed_at or "")
        to_remove = completed[: len(completed) - max_completed]
        for req in to_remove:
            del self._requests[req.id]
        return len(to_remove)


# Singleton
batch_analyzer = BatchAnalyzer()
