"""Audit log CRUD repository.

Timestamps are stored as ISO 8601 text in UTC, so they sort as text: every
query orders by (timestamp, id), newest first unless it asks for oldest first,
and pages continue after the last (timestamp, id) seen in that order (keyset
pagination, stable when timestamps repeat).

input_data and output_data are stored as JSON text that Postgres reads as jsonb, since the
filters cast them: what it can't read is replaced on the way in (_stored_json). The text columns go
in through storable_text, service and operation through storable_name (platform/stored_text.py), so
what is read back is what was stored, and log_action's own return is the entry as built.
"""

from __future__ import annotations

import json
import logging
import math
from datetime import datetime, timezone
from typing import Any

from agenttel_server.models.approval import ApprovalStatus
from agenttel_server.models.audit import (
    RECORDED_ONLY_OUTCOME,
    AuditActivityCount,
    AuditEntry,
    AuditOrder,
    AuditPage,
    AuditQuery,
    ProposalWaitEnd,
)
from agenttel_server.platform.audit_facts import (
    AVAILABILITY_SLO_TYPE,
    AVAILABILITY_WAIT_MARKER,
    CREATE_SLO_ACTION,
    LATENCY_SLO_TYPE,
    LATENCY_WAIT_MARKER,
    NOT_RUNNING_SUFFIX,
    OPERATION_KEYS,
    PROPOSAL_ACTION,
    SERVICE_KEYS,
    WAIT_ACTION,
    audit_facts,
    counts_as_action,
    ends_availability_wait,
    ends_latency_wait,
    is_availability_wait,
    is_latency_wait,
    unfilled_row_status,
)
from agenttel_server.platform.stored_text import storable_name, storable_text

logger = logging.getLogger(__name__)

_FACT_COLUMNS = ("actor_kind", "actor", "service", "operation", "outcome", "outcome_detail", "approved_by")
# Of the fact columns, service and operation are names, cut as ingest cuts them, and these three are text.
# actor_kind and outcome are the app's own words.
_NAME_FACTS = frozenset({"service", "operation"})
_TEXT_FACTS = frozenset({"actor", "outcome_detail", "approved_by"})

# audit_facts.is_decision and stands_in_for_run, in SQL (the parameter is NOT_RUNNING_SUFFIX).
_DECISION = (
    "(lower(trim(status)) IN ('approved', 'rejected')"
    " AND COALESCE(output_data::jsonb ->> 'approval_id', '') <> '')"
)
# audit_labels.who_acted, in SQL: a person's approval stored as the agent's, before a decision row was
# the person's own, reads its approver as who acted, so the actor filter finds it under people.
_APPROVAL_STORED_AS_AGENTS = f"(actor_kind = 'agent' AND approved_by IS NOT NULL AND {_DECISION})"
_ACTOR_KIND = {
    "person": f"(actor_kind = 'person' OR {_APPROVAL_STORED_AS_AGENTS})",
    "agent": f"(actor_kind = 'agent' AND NOT {_APPROVAL_STORED_AS_AGENTS})",
}
_STANDS_IN_FOR_RUN = (
    "(lower(trim(status)) = 'approved' AND ("
    "(output_data::jsonb ->> 'run_logged') = 'false'"
    " OR ((output_data::jsonb ->> 'run_logged') IS NULL"
    " AND (output_data::jsonb ->> 'execution_result') = agent_id || ?)))"
)
# audit_facts.is_latency_wait and is_availability_wait, in SQL: the marker's key is in input_data (only that
# type's is read).
_LATENCY_WAIT = (
    f"(CASE WHEN action_type = '{WAIT_ACTION}'"
    f" THEN (input_data::jsonb -> '{LATENCY_WAIT_MARKER}') IS NOT NULL ELSE false END)"
)
_AVAILABILITY_WAIT = (
    f"(CASE WHEN action_type = '{WAIT_ACTION}'"
    f" THEN (input_data::jsonb -> '{AVAILABILITY_WAIT_MARKER}') IS NOT NULL ELSE false END)"
)
# audit_facts.ends_latency_wait, in SQL: ->> reads a JSON null and a missing key alike, as NULL (only
# those two types' input_data is read).
_ENDS_LATENCY_WAIT = (
    f"(CASE WHEN action_type = '{PROPOSAL_ACTION}'"
    f" THEN COALESCE((input_data::jsonb ->> 'slo_type') = '{LATENCY_SLO_TYPE}', false)"
    f" WHEN action_type = '{WAIT_ACTION}'"
    f" THEN (input_data::jsonb -> '{LATENCY_WAIT_MARKER}') IS NULL"
    f" AND COALESCE(input_data::jsonb ->> 'slo_type', '{LATENCY_SLO_TYPE}') = '{LATENCY_SLO_TYPE}'"
    " ELSE false END)"
)
# audit_facts.ends_availability_wait, in SQL: a proposal naming no type is availability's, and a skip that is
# a wait of either type ends nothing.
_ENDS_AVAILABILITY_WAIT = (
    f"(CASE WHEN action_type = '{PROPOSAL_ACTION}'"
    f" THEN COALESCE(input_data::jsonb ->> 'slo_type', '{AVAILABILITY_SLO_TYPE}') = '{AVAILABILITY_SLO_TYPE}'"
    f" WHEN action_type = '{WAIT_ACTION}'"
    f" THEN (input_data::jsonb -> '{LATENCY_WAIT_MARKER}') IS NULL"
    f" AND (input_data::jsonb -> '{AVAILABILITY_WAIT_MARKER}') IS NULL"
    f" AND COALESCE(input_data::jsonb ->> 'slo_type', '{AVAILABILITY_SLO_TYPE}') = '{AVAILABILITY_SLO_TYPE}'"
    " ELSE false END)"
)


def _first_text_in(column: str, keys: tuple[str, ...]) -> str:
    """audit_facts._first_text, in SQL: the first of ``keys`` whose value in the jsonb ``column`` is text that
    isn't blank, trimmed of spaces (_first_text strips any whitespace); NULL when there is none."""
    return "COALESCE(" + ", ".join(
        f"NULLIF(btrim(CASE WHEN jsonb_typeof({column} -> '{key}') = 'string' THEN {column} ->> '{key}' END), '')"
        for key in keys
    ) + ")"


# The service and operation an approval request is about, read from its params as audit_facts reads them from
# an action's (storage.proposal_wait_ends).
_REQUEST_SERVICE = _first_text_in("params", SERVICE_KEYS)
_REQUEST_OPERATION = _first_text_in("params", OPERATION_KEYS)

# An entry names the SLOs in its input: input_data.slo_id when it's a string, and when input_data.slos
# is a list, each of its slo_ids that is a string (a burn-rate alert lists every SLO it was raised for).
# Anything else names none. The entry passes when it names the SLO (the parameter), or names none. The
# input is read as JSON once a row: OFFSET 0 keeps the planner from reading it again at each use. Only
# ->, ->> and jsonb_typeof read it, never jsonb's ? operator: every ? outside quotes is a placeholder
# (connection._normalize_sql).
_NAMED_SLOS = (
    " FROM (SELECT input_data::jsonb AS input_json OFFSET 0) AS row_input,"
    " LATERAL (SELECT input_json ->> 'slo_id' WHERE jsonb_typeof(input_json -> 'slo_id') = 'string'"
    " UNION ALL SELECT listed ->> 'slo_id' FROM jsonb_array_elements("
    "CASE WHEN jsonb_typeof(input_json -> 'slos') = 'array' THEN input_json -> 'slos' ELSE '[]'::jsonb END"
    ") AS listed WHERE jsonb_typeof(listed -> 'slo_id') = 'string') AS named (slo_id))"
)
_NAMES_SLO_OR_NONE = "(SELECT COALESCE(bool_or(named.slo_id = ?), TRUE)" + _NAMED_SLOS
# The SLOs on the operations of a service-wide SLO's service, in the tenant (the parameters: the SLO, the
# tenant); none when the SLO is one operation's, or isn't the tenant's. Removed ones too: an alert raised
# for one stays what the agent did then. Read once a query, ahead of the rows: inside the filter below,
# Postgres costs it once a row, and a 7-day count past its JIT threshold took 0.5 s rather than 0.07 s.
_WITH_OPERATION_SLOS = (
    "WITH operation_slos AS MATERIALIZED (SELECT operation_slo.id FROM slos AS service_slo JOIN slos AS operation_slo"
    " ON operation_slo.tenant_id = service_slo.tenant_id AND operation_slo.service_name = service_slo.service_name"
    " WHERE service_slo.id = ? AND service_slo.tenant_id = ? AND COALESCE(service_slo.operation_name, '') = ''"
    " AND COALESCE(operation_slo.operation_name, '') <> '') "
)
# A service-wide SLO's chart also lists its operations' burn-rate alerts and their clears: an entry passes as
# above, or when it's one of those that names one of _WITH_OPERATION_SLOS and isn't a person's decision.
_NAMES_SLO_OR_NONE_OR_OPERATION_ALERT = (
    "(SELECT COALESCE(bool_or(named.slo_id = ?), TRUE)"
    " OR (action_type IN ('burn_rate_alert', 'burn_rate_alert_cleared')"
    " AND COALESCE(bool_or(named.slo_id IN (SELECT id FROM operation_slos)), FALSE)"
    f" AND NOT {_DECISION})" + _NAMED_SLOS
)
# How a page reads in each order: the tenant column's order on the recorded-only read, the
# (timestamp, id) direction, and how a page continues after the last key. Oldest first reads the
# same indexes, (tenant_id, timestamp DESC, id DESC), backwards: within a tenant that is
# timestamp, id ascending, with nothing left to sort.
_PAGE_ORDER: dict[AuditOrder, tuple[str, str, str]] = {
    "newest": ("tenant_id", "DESC", "<"),
    "oldest": ("tenant_id DESC", "ASC", ">"),
}


def _stored_time(value: datetime) -> str:
    """A time as the audit table stores it: ISO 8601 in UTC (naive means UTC)."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _read_time(text: str) -> datetime:
    """A stored time as an aware datetime (naive means UTC, as _stored_time writes it)."""
    value = datetime.fromisoformat(text)
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _jsonb_key(key: object) -> object:
    """A key as Postgres reads it in jsonb: text through storable_text (a NUL dropped, half a surrogate pair
    as U+FFFD). A float key that isn't finite is the text json wrote for it, which Postgres reads: only a
    value that isn't finite is null."""
    if isinstance(key, str):
        return storable_text(key)
    if isinstance(key, float) and not math.isfinite(key):
        return "NaN" if math.isnan(key) else "Infinity" if key > 0 else "-Infinity"
    return key


def _jsonb_safe(value: object) -> object:
    """``value`` with what Postgres can't read as jsonb replaced: a float value that isn't finite (NaN, an
    infinity) is None, and text goes through storable_text, in keys too: a NUL is dropped, half a surrogate pair
    is U+FFFD, and a whole pair held as two code points is its character, which json.dumps writes as the same
    escapes. Two keys that differ only by a NUL are one key then, and so are a key's two-code-point form and its
    character, where json.dumps wrote that one twice: jsonb keeps the last of a repeated key, so what Postgres
    reads is the same. All else is as it was, a dict or list held twice or inside itself too, so json.dumps
    writes it, or refuses it, as before.

    Walks with a stack: nesting json.dumps can write mustn't overflow this.
    """
    copies: dict[int, Any] = {}  # each dict's and list's copy, by the id of what it copies: made once
    unfilled: list[Any] = []  # those whose copy is still empty

    def copied(item: object) -> object:
        if isinstance(item, str):
            return storable_text(item)
        if isinstance(item, float):
            return item if math.isfinite(item) else None
        if not isinstance(item, (dict, list, tuple)):
            return item
        if id(item) not in copies:
            copies[id(item)] = {} if isinstance(item, dict) else []
            unfilled.append(item)
        return copies[id(item)]

    safe = copied(value)
    while unfilled:
        source = unfilled.pop()
        if isinstance(source, dict):
            for key, item in source.items():
                copies[id(source)][_jsonb_key(key)] = copied(item)
        else:
            copies[id(source)].extend(copied(item) for item in source)
    return safe


def _stored_json(data: dict[str, object]) -> str:
    """Data as the audit table stores it: JSON Postgres reads as jsonb, a value JSON has no type for written
    as its str. A number that isn't finite and got past _jsonb_safe fails the write, not each read after."""
    return json.dumps(_jsonb_safe(data), default=lambda other: storable_text(str(other)), allow_nan=False)


def _stored_text(text: str | None) -> str | None:
    """A text column as the audit table stores it (storable_text); None stays None."""
    return None if text is None else storable_text(text)


def _stored_facts(facts: object) -> tuple[object, ...]:
    """The fact columns of an entry, or of audit_facts' answer, in _FACT_COLUMNS' order as the table stores
    them: service and operation through storable_name, the other text through storable_text, None as None."""
    stored: list[object] = []
    for column in _FACT_COLUMNS:
        value = getattr(facts, column)
        if value is not None and column in _NAME_FACTS:
            value = storable_name(value)
        elif column in _TEXT_FACTS:
            value = _stored_text(value)
        stored.append(value)
    return tuple(stored)


def _json_object(text: Any) -> dict[str, object]:
    try:
        value = json.loads(text) if isinstance(text, str) else text
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _optional_column(row: Any, name: str) -> Any:
    """A column a row read with an explicit column list may leave out: None then."""
    try:
        return row[name]
    except (KeyError, IndexError):
        return None


class AuditRepository:
    """Audit entry CRUD operations."""

    async def save_audit_entry(
        self, db: Any, tenant_id: str, entry: AuditEntry
    ) -> None:
        if entry.actor_kind is None:  # built by hand rather than by AuditLogger.log_action
            entry = self._with_facts(entry)
        await db.execute(
            """INSERT INTO audit_entries
                 (id, tenant_id, agent_id, action_type, description, input_data,
                  output_data, status, duration_ms, timestamp,
                  actor_kind, actor, service, operation, outcome, outcome_detail, approved_by, cycle_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                entry.id,
                tenant_id,
                storable_text(entry.agent_id),
                storable_text(entry.action_type),
                storable_text(entry.description),
                _stored_json(entry.input_data),
                _stored_json(entry.output_data),
                storable_text(entry.status),
                entry.duration_ms,
                _stored_time(entry.timestamp),
                *_stored_facts(entry),
                entry.cycle_id,
            ),
        )
        await db.commit()

    async def list_audit_entries(
        self,
        db: Any,
        tenant_id: str,
        agent_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[AuditEntry]:
        page = await self.query_audit_entries(
            db, tenant_id, AuditQuery(agent_id=agent_id), limit=limit, offset=offset,
        )
        return page.entries

    async def query_audit_entries(
        self,
        db: Any,
        tenant_id: str,
        query: AuditQuery,
        *,
        limit: int = 50,
        offset: int = 0,
        after: tuple[str, str] | None = None,
    ) -> AuditPage:
        """One page of the tenant's entries matching ``query``, in ``query.order``.

        ``after`` is the (timestamp, id) of the previous page's last entry, read in the same order.
        """
        sql, params = self._page_sql(tenant_id, query, limit=limit, offset=offset, after=after)
        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()
        more = len(rows) > limit
        rows = rows[:limit]
        next_key = (rows[-1]["timestamp"], rows[-1]["id"]) if more and rows else None
        return AuditPage(entries=[self._row_to_audit(r) for r in rows], next_key=next_key)

    def _page_sql(
        self,
        tenant_id: str,
        query: AuditQuery,
        *,
        limit: int,
        offset: int = 0,
        after: tuple[str, str] | None = None,
    ) -> tuple[str, list[object]]:
        with_, with_params = self._with(tenant_id, query)
        where, params = self._where(tenant_id, query)
        tenant_order, direction, continues = _PAGE_ORDER[query.order]
        order = f"timestamp {direction}, id {direction}"
        if query.exclude_outcomes == (RECORDED_ONLY_OUTCOME,):
            # Left out, the newest rows can all be only recorded (a long record-only period),
            # and idx_audit_ts would walk every one of them on each read. The planner can't
            # see that, so it's told which order to use: tenant first (not an equality, or it
            # drops it from the order) is the order of idx_audit_tenant_time_not_skipped alone,
            # read forwards for newest first and backwards (tenant_id DESC) for oldest first.
            where[0], params[0] = "tenant_id = ANY(?::text[])", [tenant_id]
            order = f"{tenant_order}, {order}"
        if after is not None:
            where.append(f"(timestamp, id) {continues} (?, ?)")
            params.extend(after)
        sql = (
            f"{with_}SELECT * FROM audit_entries WHERE {' AND '.join(where)} "
            f"ORDER BY {order} LIMIT ? OFFSET ?"
        )
        return sql, [*with_params, *params, limit + 1, offset]

    async def count_audit_entries(
        self,
        db: Any,
        tenant_id: str,
        agent_id: str | None = None,
        *,
        query: AuditQuery | None = None,
    ) -> int:
        query = query or AuditQuery(agent_id=agent_id)
        with_, with_params = self._with(tenant_id, query)
        where, params = self._where(tenant_id, query)
        sql = f"{with_}SELECT COUNT(*) FROM audit_entries WHERE {' AND '.join(where)}"
        async with db.execute(sql, [*with_params, *params]) as cur:
            row = await cur.fetchone()
        return row[0] if row else 0

    async def audit_activity(
        self, db: Any, tenant_id: str, start: datetime, end: datetime,
    ) -> list[AuditActivityCount]:
        """Rows in [start, end) that stand for an action carried out, refused or only recorded,
        grouped by actor, action type, outcome, service, operation and the latency decision they
        are, if any, and the availability decision likewise: a wait, or one that ends a wait
        (audit_facts.counts_as_action, is_latency_wait, ends_latency_wait, is_availability_wait,
        ends_availability_wait), each group with its newest row's time, so the summary can tell which
        of an operation's latency decisions came last. A person's approval that stands in for its
        run counts as the run: the agent's.

        One grouped query over the rows with facts (idx_audit_tenant_time), and one read of
        the rows still missing them (before the start-up backfill reaches them), whose facts
        are derived here as ``_row_to_audit`` does.
        """
        lo, hi = _stored_time(start), _stored_time(end)
        async with db.execute(
            f"""SELECT CASE WHEN decision AND run THEN 'agent' ELSE actor_kind END AS actor_kind,
                       CASE WHEN decision AND run THEN agent_id ELSE actor END AS actor,
                       action_type, outcome, service, operation, latency_wait, ends_latency_wait,
                       availability_wait, ends_availability_wait,
                       COUNT(*) AS n, MAX(timestamp) AS last_at
                FROM (
                    SELECT agent_id, actor_kind, actor, action_type, outcome, service, operation, timestamp,
                           {_DECISION} AS decision, {_STANDS_IN_FOR_RUN} AS run,
                           {_LATENCY_WAIT} AS latency_wait, {_ENDS_LATENCY_WAIT} AS ends_latency_wait,
                           {_AVAILABILITY_WAIT} AS availability_wait,
                           {_ENDS_AVAILABILITY_WAIT} AS ends_availability_wait
                    FROM audit_entries
                    WHERE tenant_id = ? AND timestamp >= ? AND timestamp < ?
                      AND actor_kind IS NOT NULL
                      AND outcome IN ('executed', 'failed', 'denied', 'skipped')
                ) AS counted
                WHERE NOT (decision AND NOT run)
                GROUP BY 1, 2, action_type, outcome, service, operation, latency_wait, ends_latency_wait,
                         availability_wait, ends_availability_wait""",
            (NOT_RUNNING_SUFFIX, tenant_id, lo, hi),
        ) as cur:
            rows = await cur.fetchall()
        # by group: [count, the newest row's time]
        counts: dict[tuple, list] = {
            (
                r["actor_kind"], r["actor"], r["action_type"], r["outcome"], r["service"], r["operation"],
                bool(r["latency_wait"]), bool(r["ends_latency_wait"]),
                bool(r["availability_wait"]), bool(r["ends_availability_wait"]),
            ): [r["n"], _read_time(r["last_at"])]
            for r in rows
        }

        async with db.execute(
            """SELECT agent_id, action_type, description, input_data, output_data, status, timestamp
               FROM audit_entries
               WHERE tenant_id = ? AND timestamp >= ? AND timestamp < ? AND actor_kind IS NULL""",
            (tenant_id, lo, hi),
        ) as cur:
            missing = await cur.fetchall()
        for r in missing:
            output_data = _json_object(r["output_data"])
            status = r["status"] or ""
            if not counts_as_action(r["agent_id"], status, output_data):
                continue
            input_data = _json_object(r["input_data"])
            facts = audit_facts(
                agent_id=r["agent_id"],
                action_type=r["action_type"],
                description=r["description"] or "",
                input_data=input_data,
                output_data=output_data,
                status=unfilled_row_status(status),
            )
            key = (
                facts.actor_kind, facts.actor, r["action_type"], facts.outcome, facts.service, facts.operation,
                is_latency_wait(r["action_type"], input_data), ends_latency_wait(r["action_type"], input_data),
                is_availability_wait(r["action_type"], input_data), ends_availability_wait(r["action_type"], input_data),
            )
            at = _read_time(r["timestamp"])
            group = counts.setdefault(key, [0, at])
            group[0] += 1
            group[1] = max(group[1], at)

        return [
            AuditActivityCount(
                actor_kind=actor_kind, actor=actor, action_type=action_type, outcome=outcome,
                service=service, operation=operation, latency_wait=latency_wait,
                ends_latency_wait=ends_wait, availability_wait=availability_wait,
                ends_availability_wait=ends_availability, count=n, last_at=last_at,
            )
            for (
                actor_kind, actor, action_type, outcome, service, operation,
                latency_wait, ends_wait, availability_wait, ends_availability,
            ), (n, last_at) in counts.items()
        ]

    async def proposal_wait_ends(
        self, db: Any, tenant_id: str, start: datetime, end: datetime,
    ) -> list[ProposalWaitEnd]:
        """What ends an operation's waits that its audit rows don't say, by service, operation and SLO type
        (latency or availability), in one grouped query over the tenant's approvals and SLOs:

            a request in [start, end) to propose an SLO of the type on it (approvals, by created_at),
              whatever came of it: the agent asks once the operation is ready, so it has stopped waiting.
              The agent loop's request has a pending audit row, which isn't counted
            a request in [start, end) to create an SLO of the type on it (the action gate's, which has no
              audit row), only while it waited for a person at ``end`` (pending, or decided or closed at
              ``end`` or later): one turned down or closed leaves the agent waiting, and an approved one
              ends the wait with the SLO it makes
            an SLO of the type made on it in [start, end) (slos.created_at), removed since or not: a
              person's through POST /api/slos has no audit row, and accepting a proposal writes the
              person's, which isn't a proposal
            an SLO of the type it has at ``end``: made before it and not removed by then (has_slo)

        A request whose params name no type is availability's, the default of both actions.
        """
        async with db.execute(
            f"""SELECT service, operation, slo_type, MAX(made_at) AS last_at, bool_or(held) AS has_slo
                FROM (
                    SELECT {_REQUEST_SERVICE} AS service, {_REQUEST_OPERATION} AS operation,
                           COALESCE(params ->> 'slo_type', '{AVAILABILITY_SLO_TYPE}') AS slo_type,
                           created_at::timestamptz AS made_at, false AS held
                    FROM approvals
                    WHERE tenant_id = ?
                      AND created_at::timestamptz >= ?::timestamptz AND created_at::timestamptz < ?::timestamptz
                      AND (
                        action_type = '{PROPOSAL_ACTION}'
                        OR action_type = '{CREATE_SLO_ACTION}' AND (
                          status = '{ApprovalStatus.PENDING.value}' OR resolved_at::timestamptz >= ?::timestamptz
                        )
                      )
                    UNION ALL
                    SELECT service_name, NULLIF(operation_name, ''), slo_type,
                           CASE WHEN created_at >= ?::timestamptz THEN created_at END,
                           removed_at IS NULL OR removed_at >= ?::timestamptz
                    FROM slos
                    WHERE tenant_id = ? AND created_at < ?::timestamptz
                      AND (created_at >= ?::timestamptz OR removed_at IS NULL OR removed_at >= ?::timestamptz)
                ) AS ends
                WHERE service IS NOT NULL AND slo_type IN ('{LATENCY_SLO_TYPE}', '{AVAILABILITY_SLO_TYPE}')
                GROUP BY service, operation, slo_type""",
            (tenant_id, start, end, end, start, end, tenant_id, end, start, end),
        ) as cur:
            rows = await cur.fetchall()
        return [
            ProposalWaitEnd(
                service=r["service"], operation=r["operation"], slo_type=r["slo_type"],
                last_at=r["last_at"], has_slo=bool(r["has_slo"]),
            )
            for r in rows
        ]

    async def backfill_facts(self, db: Any, *, batch_size: int = 500) -> int:
        """Fill the fact columns of rows written before they existed; returns how many.

        Touches only rows whose facts are still NULL (a partial index finds them),
        each from its own data, so it is safe to run on every start and from two
        workers at once.
        """
        filled = 0
        last_id = ""
        while True:
            async with db.execute(
                """SELECT id, agent_id, action_type, description, input_data, output_data, status
                   FROM audit_entries WHERE actor_kind IS NULL AND id > ?
                   ORDER BY id LIMIT ?""",
                (last_id, batch_size),
            ) as cur:
                rows = await cur.fetchall()
            if not rows:
                return filled
            updates = []
            for r in rows:
                facts = audit_facts(
                    agent_id=r["agent_id"],
                    action_type=r["action_type"],
                    description=r["description"] or "",
                    input_data=_json_object(r["input_data"]),
                    output_data=_json_object(r["output_data"]),
                    status=unfilled_row_status(r["status"] or ""),
                )
                updates.append((*_stored_facts(facts), r["id"]))
            await db.executemany(
                f"""UPDATE audit_entries SET {', '.join(f'{c} = ?' for c in _FACT_COLUMNS)}
                    WHERE id = ? AND actor_kind IS NULL""",
                updates,
            )
            filled += len(rows)
            last_id = rows[-1]["id"]

    @staticmethod
    def _with(tenant_id: str, query: AuditQuery) -> tuple[str, list[object]]:
        """What the read of ``query`` starts with, and its parameters: the operations' SLOs its SLO filter
        reads (_where), or nothing."""
        if query.slo_id and query.operation_alerts:
            return _WITH_OPERATION_SLOS, [query.slo_id, tenant_id]
        return "", []

    @staticmethod
    def _where(tenant_id: str, query: AuditQuery) -> tuple[list[str], list[object]]:
        where: list[str] = ["tenant_id = ?"]
        params: list[object] = [tenant_id]
        for column, value in (
            ("agent_id", query.agent_id),
            ("action_type", query.action_type),
            ("outcome", query.outcome),
            ("service", query.service and storable_name(query.service)),  # as save_audit_entry stores it
            ("cycle_id", query.cycle_id),
        ):
            if value:
                where.append(f"{column} = ?")
                params.append(value)
        if query.actor_kind:
            where.append(_ACTOR_KIND[query.actor_kind])
        if query.slo_id and query.operation_alerts:  # with _with's operation_slos
            where.append(_NAMES_SLO_OR_NONE_OR_OPERATION_ALERT)
            params.append(query.slo_id)
        elif query.slo_id:
            where.append(_NAMES_SLO_OR_NONE)
            params.append(query.slo_id)
        if query.action_types:
            where.append("action_type = ANY(?::text[])")
            params.append(list(query.action_types))
        if query.exclude_action_types:
            where.append("action_type <> ALL(?::text[])")
            params.append(list(query.exclude_action_types))
        # Rows whose facts aren't filled yet predate every excluded outcome but none.
        if query.exclude_outcomes == (RECORDED_ONLY_OUTCOME,):
            # A constant: a partial index only answers a predicate the planner can prove, so
            # this is word for word the predicate of idx_audit_tenant_time_not_skipped.
            where.append(f"(outcome IS NULL OR outcome <> '{RECORDED_ONLY_OUTCOME}')")
        elif query.exclude_outcomes:
            where.append("(outcome IS NULL OR outcome <> ALL(?::text[]))")
            params.append(list(query.exclude_outcomes))
        if query.start is not None:
            where.append("timestamp >= ?")
            params.append(_stored_time(query.start))
        if query.end is not None:
            where.append("timestamp < ?")
            params.append(_stored_time(query.end))
        return where, params

    def _row_to_audit(self, r: Any) -> AuditEntry:
        entry = AuditEntry(
            id=r["id"],
            agent_id=r["agent_id"],
            action_type=r["action_type"],
            description=r["description"],
            input_data=_json_object(r["input_data"]),
            output_data=_json_object(r["output_data"]),
            status=r["status"],
            duration_ms=r["duration_ms"],
            timestamp=datetime.fromisoformat(r["timestamp"]),
            **{column: r[column] for column in _FACT_COLUMNS},
            cycle_id=_optional_column(r, "cycle_id"),
        )
        # Written before the facts existed, and not filled yet: derive them.
        return entry if entry.actor_kind is not None else self._with_facts(entry)

    @staticmethod
    def _with_facts(entry: AuditEntry) -> AuditEntry:
        facts = audit_facts(
            agent_id=entry.agent_id,
            action_type=entry.action_type,
            description=entry.description,
            input_data=entry.input_data,
            output_data=entry.output_data,
            status=unfilled_row_status(entry.status),
            service=entry.service,
            operation=entry.operation,
        )
        return entry.model_copy(update=facts.as_dict())
