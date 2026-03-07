"""Tenant context — holds tenant_id for multi-tenancy via contextvars.

Each incoming request sets the tenant_id in the context variable.  Storage
methods, agent loops, and background tasks read it to scope data access.
"""

from __future__ import annotations

from contextvars import ContextVar

_tenant_id_var: ContextVar[str | None] = ContextVar("tenant_id", default=None)

DEFAULT_TENANT_ID = "default"


def get_tenant_id() -> str:
    """Return the current tenant_id from request context.

    Falls back to DEFAULT_TENANT_ID if no context is set (e.g. during
    startup, migrations, or tests that haven't set a tenant).
    """
    return _tenant_id_var.get() or DEFAULT_TENANT_ID


def set_tenant_id(tenant_id: str) -> None:
    """Set tenant_id for the current async context."""
    _tenant_id_var.set(tenant_id)


def clear_tenant_id() -> None:
    """Clear tenant_id (reset to None)."""
    _tenant_id_var.set(None)
