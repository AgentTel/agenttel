"""Repository modules for domain-specific storage operations."""

from agenttel_server.platform.storage.repositories.agent_memory import AgentMemoryRepository
from agenttel_server.platform.storage.repositories.agent_settings import AgentSettingsRepository
from agenttel_server.platform.storage.repositories.alert_history import AlertHistoryRepository
from agenttel_server.platform.storage.repositories.alert_rules import AlertRuleRepository
from agenttel_server.platform.storage.repositories.approvals import ApprovalRepository
from agenttel_server.platform.storage.repositories.audit import AuditRepository
from agenttel_server.platform.storage.repositories.correction_windows import (
    CorrectionWindowRepository,
)
from agenttel_server.platform.storage.repositories.deploy_freezes import DeployFreezeRepository
from agenttel_server.platform.storage.repositories.deployments import DeploymentRepository
from agenttel_server.platform.storage.repositories.health import HealthRepository
from agenttel_server.platform.storage.repositories.incidents import IncidentRepository
from agenttel_server.platform.storage.repositories.ingest_usage import IngestUsageRepository
from agenttel_server.platform.storage.repositories.llm_usage import LLMUsageRepository
from agenttel_server.platform.storage.repositories.metrics import MetricsRepository
from agenttel_server.platform.storage.repositories.notifications import NotificationRepository
from agenttel_server.platform.storage.repositories.services import ServiceRepository
from agenttel_server.platform.storage.repositories.slos import SloRepository

__all__ = [
    "AgentMemoryRepository",
    "AgentSettingsRepository",
    "AlertHistoryRepository",
    "AlertRuleRepository",
    "ApprovalRepository",
    "AuditRepository",
    "CorrectionWindowRepository",
    "DeployFreezeRepository",
    "DeploymentRepository",
    "HealthRepository",
    "IncidentRepository",
    "IngestUsageRepository",
    "LLMUsageRepository",
    "MetricsRepository",
    "NotificationRepository",
    "ServiceRepository",
    "SloRepository",
]
