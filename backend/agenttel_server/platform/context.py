"""Tenant context — holds tenant_id for multi-tenancy via contextvars.

Each incoming request sets the tenant_id in the context variable.  Storage
methods, agent loops, and background tasks read it to scope data access.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

# While a dry run is going: the agent memory it wrote, which goes no further than the run.
# In the context, not on the agent: a real cycle of the same agent can run alongside it.
_dry_run_writes: ContextVar[dict[tuple[str, str], dict[str, object]] | None] = ContextVar(
    "dry_run_writes", default=None,
)

_tenant_id_var: ContextVar[str | None] = ContextVar("tenant_id", default=None)

DEFAULT_TENANT_ID = "default"

# The install's own tenant: its admin is the platform admin, and only it uses what the
# operator set up for the install, such as the server's mail settings.
PLATFORM_TENANT = DEFAULT_TENANT_ID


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


def is_install_tenant() -> bool:
    """Whether the tenant in context is the install's own. No tenant in context is no one's: this fails closed.

    Unlike ``get_tenant_id``, which storage reads, it doesn't fall back to the default tenant.
    """
    return _tenant_id_var.get() == PLATFORM_TENANT


@contextmanager
def dry_run() -> Iterator[None]:
    """A dry run of whatever runs in this block: agents see what they'd decide and act on
    nothing. Their memory writes stay in the run (AgentMemory), so no stamp holds back the next
    real action and no count moves."""
    token = _dry_run_writes.set({})
    try:
        yield
    finally:
        _dry_run_writes.reset(token)


def in_dry_run() -> bool:
    return _dry_run_writes.get() is not None


def dry_run_writes(agent_id: str, tenant_id: str) -> dict[str, object] | None:
    """The memory an agent wrote in this dry run, or None outside one."""
    writes = _dry_run_writes.get()
    return None if writes is None else writes.setdefault((agent_id, tenant_id), {})
