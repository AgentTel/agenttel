"""A save that names a row by an id another tenant's row already has writes nothing, and says so.

Most tables keyed by id alone (notification channels, approvals, alert rules, SLOs and the rest) hold every
tenant's rows under one primary key. A save is an upsert on that key, so without a check its update would
change the other tenant's row and leave it in that tenant::

    save as tenant B, with an id of tenant A's row
      INSERT ... ON CONFLICT(id) DO UPDATE SET ... WHERE <table>.tenant_id = excluded.tenant_id
        ──▶ no row written: A's row as it was
        ──▶ AnotherTenantsRowError, raised by the repository

A save's own ids are new ULIDs and UUIDs, and the routes read a row in the caller's tenant before they save
it, so this is a bug or a collision wherever it's raised. It isn't the caller's to answer: like any other
storage error it reaches the client as a 500.
"""

from __future__ import annotations

from typing import Any


class AnotherTenantsRowError(RuntimeError):
    """A save named a row by an id another tenant's row has. Nothing was written."""

    def __init__(self, table: str, row_id: str) -> None:
        super().__init__(f"{table} {row_id!r} is another tenant's row: nothing was saved")
        self.table = table
        self.row_id = row_id


async def owned_by_another_tenant(db: Any, table: str, row_id: str, tenant_id: str) -> bool:
    """Whether ``table`` has a row with this id in a tenant other than ``tenant_id``.

    ``table`` is one of the repositories' own table names, never a caller's value.
    """
    async with db.execute(f"SELECT tenant_id FROM {table} WHERE id = ?", (row_id,)) as cur:
        row = await cur.fetchone()
    return row is not None and row["tenant_id"] != tenant_id


async def refuse_another_tenants_row(db: Any, written: int, table: str, row_id: str, tenant_id: str) -> None:
    """After an upsert whose update runs only on the tenant's own row, ``written`` the rows it wrote:
    raise when it wrote none because the id is another tenant's. A save that wrote nothing for a reason of
    its own (an SLO already removed, say) still returns."""
    if written == 0 and await owned_by_another_tenant(db, table, row_id, tenant_id):
        raise AnotherTenantsRowError(table, row_id)
