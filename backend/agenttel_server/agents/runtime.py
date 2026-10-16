"""AgentRuntime — dependency injection container for agents.

Holds references to all shared platform services so agents don't
import module-level singletons directly.  This enables:
  - Independent agent deployment (each worker gets its own runtime)
  - Easy testing (swap real services for mocks)
  - Multi-tenancy (runtime scoped to tenant context)
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from agenttel_server.platform.approval import ApprovalWorkflow
    from agenttel_server.platform.audit import AuditLogger
    from agenttel_server.platform.bus.base import MessageBus
    from agenttel_server.platform.notifications import NotificationService
    from agenttel_server.platform.policy import PolicyEngine
    from agenttel_server.platform.storage import StorageBackend
    from agenttel_server.platform.telemetry.mcp_client import MCPClient
    from agenttel_server.platform.telemetry.query import QueryEngine

logger = logging.getLogger(__name__)


@dataclass
class AgentRuntime:
    """Dependency injection container for agent services.

    All fields are lazy-loaded from module singletons by default,
    but can be overridden for testing or multi-tenant deployments.
    """

    storage: StorageBackend = field(default=None)  # type: ignore[assignment]
    policy_engine: PolicyEngine = field(default=None)  # type: ignore[assignment]
    audit_logger: AuditLogger = field(default=None)  # type: ignore[assignment]
    approval_workflow: ApprovalWorkflow = field(default=None)  # type: ignore[assignment]
    notification_service: NotificationService = field(default=None)  # type: ignore[assignment]
    query_engine: QueryEngine = field(default=None)  # type: ignore[assignment]
    mcp_client: MCPClient = field(default=None)  # type: ignore[assignment]
    bus: MessageBus = field(default=None)  # type: ignore[assignment]
    llm_provider_factory: Callable[..., Any] = field(default=None)  # type: ignore[assignment]


    def __post_init__(self) -> None:
        """Fill in any None fields from module-level singletons."""
        if self.storage is None:
            from agenttel_server.data.storage import storage

            self.storage = storage
        if self.policy_engine is None:
            from agenttel_server.core.policy import policy_engine

            self.policy_engine = policy_engine
        if self.audit_logger is None:
            from agenttel_server.core.audit import audit_logger

            self.audit_logger = audit_logger
        if self.approval_workflow is None:
            from agenttel_server.core.approval import approval_workflow

            self.approval_workflow = approval_workflow
        if self.notification_service is None:
            from agenttel_server.core.notifications import notification_service

            self.notification_service = notification_service
        if self.query_engine is None:
            from agenttel_server.data.query import query_engine

            self.query_engine = query_engine
        if self.mcp_client is None:
            from agenttel_server.data.mcp_client import mcp_client

            self.mcp_client = mcp_client
        if self.bus is None:
            from agenttel_server.platform.bus.memory import InMemoryBus

            self.bus = InMemoryBus()
        if self.llm_provider_factory is None:
            from agenttel_server.llm.base import get_provider

            self.llm_provider_factory = get_provider



_runtime_instance: AgentRuntime | None = None


def get_runtime() -> AgentRuntime | None:
    """Return the global AgentRuntime singleton (set during app startup)."""
    return _runtime_instance


def set_runtime(runtime: AgentRuntime) -> None:
    """Set the global AgentRuntime singleton. Called once during app startup."""
    global _runtime_instance
    _runtime_instance = runtime


def create_default_runtime() -> AgentRuntime:
    """Create a runtime with all default (singleton) services.

    This is the standard way to create a runtime for production use.
    """
    return AgentRuntime()
