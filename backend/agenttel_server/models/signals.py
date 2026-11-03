"""A structured metric signal, emitted by an agent's tools for other agents to read."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class Signal(BaseModel):
    """A structured metric signal emitted by an agent tool."""
    agent_id: str = Field(default="", description="Which agent produced this signal (e.g. 'slo-agent')")
    metric_name: str = Field(default="", description="Metric identifier (e.g. 'burn_rate')")
    direction: str = Field(default="unknown", description="'up', 'down', 'stable', or 'unknown'")
    value: float | None = Field(default=None, description="Current metric value (optional)")
    threshold: float | None = Field(default=None, description="Normal baseline value (optional)")
    source_tool: str = Field(default="", description="Tool name that produced this (e.g. 'get_budget_status')")
    service: str = Field(default="", description="Service this signal is about")
    timestamp: datetime | None = Field(default=None, description="When the event occurred (not when tool was called)")
