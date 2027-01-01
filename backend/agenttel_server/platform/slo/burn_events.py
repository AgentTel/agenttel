"""What the burn-alert events carry: ``EventType.SLO_BURN_ALERT_FIRED`` and ``SLO_BURN_CLEARED``.

The SLO agent publishes them on the agent event bus, one per SLO and severity:

    burn-rate alert goes out ─────▶ SLO_BURN_ALERT_FIRED, for each SLO the alert names
    measured quiet runs counted ──▶ SLO_BURN_CLEARED, for that severity, with or after each more severe
    a severity's short window       one still open
    the SLO is removed ───────────▶ SLO_BURN_CLEARED, reason "slo_removed", for each open severity

An alert held back (a page already out for that SLO) publishes nothing. A run where an SLO has no
requests in its windows clears nothing: "No data" isn't a burn that stopped. A severity clears after
measured runs have shown its rows under threshold for its short window: only the time between two
measured quiet runs in a row counts, so a run with no requests neither counts toward that wait nor
starts it again.

One outage, one key. Both events carry ``dedup_key`` (``outage_key``), ``<tenant>:<service>``: every burn alert
on a service, of any SLO and severity, shares it, so availability and latency burning on checkout are one outage,
and a high alert that becomes critical is the same one. An alert within it is its SLO, severity and ``fired_at``.
The outage is over when its last open alert clears: the last cleared event of that clear has ``ends_outage``
True. When the open alerts can't be read, none has. A clear decided earlier that runs late can end the same key
again: closing a closed outage is harmless, so a consumer acts on the key, not on counting these events.

    checkout: POST /pay availability high fires ──▶ fired      key t1:checkout
              POST /pay availability critical ────▶ fired      key t1:checkout   (same outage, now critical)
              GET /cart latency high fires ───────▶ fired      key t1:checkout
              POST /pay clears (both severities) ─▶ cleared ×2 key t1:checkout   ends_outage False
              GET /cart clears ───────────────────▶ cleared    key t1:checkout   ends_outage True

A cleared alert never fires again on the same measurements: it clears only once no row of its SLO fires, and a
burn that comes back after it is a new alert, with a new ``fired_at``.

Events can be missed (a consumer that was down), so the alerts still open can also be read from storage:
``read_open_burn_alerts`` gives each with its outage key, SLO, service, operation, type, severity,
``fired_at`` and the quiet time it has counted toward its clear, and ``burn_alert_clears`` when each one's last clear was decided, so a consumer that missed the
cleared event still has the time the burn stopped, not the time it looked.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timedelta
from typing import Literal, TypedDict

logger = logging.getLogger(__name__)

ClearedReason = Literal["stopped_firing", "slo_removed"]


class BurnAlertFired(TypedDict):
    slo_id: str
    slo_name: str
    service: str
    operation: str  # "" for an SLO on the whole service
    slo_type: str  # "availability", "latency", ...
    severity: str  # the row that fired: "critical", "high", "medium"
    long_window_hours: float
    short_window_minutes: float
    long_burn_rate: float  # the burn over the row's long window, the figure the alert gives
    short_burn_rate: float
    burn_rate: float | None  # the last hour's; None without requests in it
    budget_remaining: float  # a fraction: 0.62 is 62% left
    projected_exhaustion_hours: float | None
    fired_at: str  # ISO-8601, UTC
    link: str  # the SLO's page in the app: /slos/<slo_id>
    dedup_key: str


class BurnCleared(TypedDict):
    slo_id: str
    slo_name: str
    service: str
    operation: str
    slo_type: str
    severity: str  # the severity whose alert this ends
    reason: ClearedReason
    budget_remaining: float | None  # as measured on the run that cleared it; None once the SLO is removed
    fired_at: str  # when that severity's alert went out
    cleared_at: str
    link: str
    dedup_key: str
    ends_outage: bool  # the clear's last event on its service, which it leaves with no burn alert open


def outage_key(tenant_id: str, service: str) -> str:
    """``<tenant>:<service>``: the one key of an outage on a service, the ``dedup_key`` of every burn alert on it,
    whatever its SLO or severity, fired or cleared. The only place burn alerts are grouped into outages."""
    return f"{tenant_id}:{service}"


# What kind of alert a burn's page is, for a channel that groups alerts by class (PagerDuty's ``class``).
BURN_EVENT_CLASS = "slo_burn_rate"


def slo_link(slo_id: str) -> str:
    return f"/slos/{slo_id}"


# Where the SLO agent keeps its burn alerts in agent_memory: its agent id and its keys. Only the agent's cycle
# writes them; anything else reads them from storage (open_burn_alert_keys).
BURN_AGENT = "slo-agent"
# {slo_id: {severity: {"fired_at", "slo_name", "service", "operation", "slo_type", "quiet_seconds"?,
# "last_quiet_at"?}}}: each SLO and severity whose burn-rate alert fired and hasn't cleared. A clear decided for
# one leaves it listed until the clear runs.
OPEN_BURN_ALERTS = "open_burn_alerts"
# In an open alert, its wait: the measured quiet time it has counted (seconds), and the last run that counted as
# measured quiet (ISO-8601). A measured quiet run adds the time since the last one and becomes the last one; the
# alert clears once the counted time reaches its short window. A run with no data, or that didn't measure the SLO
# (one that failed before it could, too), drops the last one and keeps the counted time. A run that measures a burn drops both, and so do a fire and an
# agent that acts again after record-only.
QUIET_SECONDS = "quiet_seconds"
LAST_QUIET_AT = "last_quiet_at"
# A clear decided for one SLO and severity: {"fired_at": the alert it clears, "at": when decided, "ran": True once
# its cleared events went out}.
BURN_CLEARED_PREFIX = "burn_cleared_"
# An SLO's last clear, kept for whoever its resolve message missed: ``cleared_at``, and the words' ``entry``.
RESOLVE_KEPT_PREFIX = "resolve_kept_"
# How long a resolve message that missed someone is tried again for them.
RESOLVE_KEPT_FOR = timedelta(hours=24)

OpenBurnAlerts = dict[str, dict[str, dict[str, object]]]
# storage.load_agent_memory_prefix's shape: (agent_id, tenant_id, prefix) -> {key: value}
LoadPrefix = Callable[[str, str, str], Awaitable[Mapping[str, object]]]


def burn_cleared_stamp(slo_id: str, severity: str) -> str:
    """The stamp of a clear decided for one SLO and severity: {"fired_at": the alert it clears, "at": when}, and
    "ran": True once the clear ran (its cleared events went out). The SLO agent reads and writes it through its
    cadence_key, so a clear only recorded has its own."""
    return f"{BURN_CLEARED_PREFIX}{slo_id}_{severity}"


def clear_decided(stamp: object, fired_at: str) -> bool:
    """Whether ``stamp`` (``burn_cleared_stamp``) is a clear decided for the alert that fired at ``fired_at``."""
    return isinstance(stamp, Mapping) and str(stamp.get("fired_at") or "") == fired_at


def open_alerts(value: object) -> OpenBurnAlerts:
    """The open alerts in a stored ``OPEN_BURN_ALERTS`` value, leaving out anything that isn't one: a value that
    isn't a mapping has none."""
    if not isinstance(value, Mapping):
        return {}
    return {
        str(slo_id): {str(sev): dict(alert) for sev, alert in severities.items() if isinstance(alert, Mapping)}
        for slo_id, severities in value.items() if isinstance(severities, Mapping)
    }


def still_open_since(
    opened: Mapping[str, Mapping[str, Mapping[str, object]]], slo_id: str, severity: str,
    clear_stamp: Callable[[str], object],
) -> str:
    """When this SLO's alert of ``severity`` first fired, while it's open: firing again (after a notice that didn't
    get out, or past its window) is the same alert, and its events carry that first fired_at. One whose clear was
    already decided is over, though it's still listed (that clear never took it out): firing again opens a new one.
    "" when none is open. ``clear_stamp``: the clear's stamp (``burn_cleared_stamp``) as the agent's policy reads
    it, the real one when acting. A stamp that can't be read is taken as no clear decided."""
    first = str((opened.get(slo_id, {}).get(severity) or {}).get("fired_at") or "")
    if not first:
        return ""
    try:
        stamp = clear_stamp(burn_cleared_stamp(slo_id, severity))
    except Exception as exc:
        logger.warning("Couldn't read the clear stamp of SLO %s (%s)", slo_id, type(exc).__name__)
        stamp = None
    return "" if clear_decided(stamp, first) else first


class OpenBurnAlert(TypedDict):
    dedup_key: str  # its outage's (outage_key)
    slo_id: str
    slo_name: str
    service: str
    operation: str  # "" for an SLO on the whole service
    slo_type: str  # "availability", "latency", ...; "" for one saved without it
    severity: str
    fired_at: str  # ISO-8601, UTC: when this severity's alert first went out, as its fired event carried it
    link: str
    # The measured quiet time it has counted toward its clear, in seconds (QUIET_SECONDS): 0.0 on the first quiet
    # run, kept through a run with no data. None while no wait has started: it fired, or burned again since.
    quiet_seconds: float | None


def _quiet_seconds(alert: Mapping[str, object]) -> float | None:
    """A stored open alert's ``QUIET_SECONDS``; None when absent or not a number."""
    seconds = alert.get(QUIET_SECONDS)
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not math.isfinite(seconds):
        return None
    return float(seconds)


def open_alert_list(tenant_id: str, value: object, stamps: Mapping[str, object]) -> list[OpenBurnAlert] | None:
    """The open alerts in a stored ``OPEN_BURN_ALERTS`` ``value`` whose clear wasn't decided, by the clear stamps in
    ``stamps`` (key -> stored value), the oldest first. Nothing stored (None) is none open; a value that isn't a
    mapping can't be read: None."""
    if value is None:
        return []
    if not isinstance(value, Mapping):
        return None
    alerts = [
        OpenBurnAlert(
            dedup_key=outage_key(tenant_id, str(alert.get("service") or "")),
            slo_id=slo_id,
            slo_name=str(alert.get("slo_name") or ""),
            service=str(alert.get("service") or ""),
            operation=str(alert.get("operation") or ""),
            slo_type=str(alert.get("slo_type") or ""),
            severity=severity,
            fired_at=str(alert.get("fired_at") or ""),
            link=slo_link(slo_id),
            quiet_seconds=_quiet_seconds(alert),
        )
        for slo_id, severities in open_alerts(value).items()
        for severity, alert in severities.items()
        if not clear_decided(stamps.get(burn_cleared_stamp(slo_id, severity)), str(alert.get("fired_at") or ""))
    ]
    return sorted(alerts, key=lambda a: (a["fired_at"], a["service"], a["slo_id"], a["severity"]))


class BurnClear(TypedDict):
    slo_id: str
    severity: str
    fired_at: str  # the alert the clear ends, as its events carried it
    cleared_at: str  # when the clear was decided, or carried out once it was


def clear_times(stamps: Mapping[str, object]) -> list[BurnClear]:
    """Each clear decided in ``stamps`` (key -> stored ``burn_cleared_stamp`` value): the alert it ends (its SLO,
    severity and ``fired_at``) and when. A stamp that isn't a clear (none decided, or not readable) is left out."""
    clears: list[BurnClear] = []
    for key, stamp in stamps.items():
        if not key.startswith(BURN_CLEARED_PREFIX) or not isinstance(stamp, Mapping):
            continue
        fired_at, cleared_at = str(stamp.get("fired_at") or ""), str(stamp.get("at") or "")
        slo_id, _, severity = key[len(BURN_CLEARED_PREFIX):].rpartition("_")
        if slo_id and severity and cleared_at:
            clears.append(BurnClear(slo_id=slo_id, severity=severity, fired_at=fired_at, cleared_at=cleared_at))
    return sorted(clears, key=lambda c: (c["cleared_at"], c["slo_id"], c["severity"]))


async def _read_clears(tenant_id: str, load: LoadPrefix) -> list[BurnClear] | None:
    """``burn_alert_clears`` with the storage read passed in."""
    try:
        return clear_times(await load(BURN_AGENT, tenant_id, BURN_CLEARED_PREFIX))
    except Exception as exc:
        logger.warning("Couldn't read the burn alerts' clears (%s)", type(exc).__name__)
        return None


async def _read_open(tenant_id: str, load: LoadPrefix) -> list[OpenBurnAlert] | None:
    """``read_open_burn_alerts`` with the storage read passed in."""
    try:
        # The open alerts first, then the clear stamps. A clear is stamped when it's decided, before it runs and
        # takes its alert out, so a clear decided between the two reads is seen as decided, and an alert listed
        # on the first read is left out only if its clear was decided by the second.
        opened = await load(BURN_AGENT, tenant_id, OPEN_BURN_ALERTS)
        stamps = await load(BURN_AGENT, tenant_id, BURN_CLEARED_PREFIX)
        alerts = open_alert_list(tenant_id, opened.get(OPEN_BURN_ALERTS), stamps)
    except Exception as exc:
        logger.warning("Couldn't read the open burn alerts (%s)", type(exc).__name__)
        return None
    if alerts is None:
        logger.warning("The open burn alerts aren't readable: not a mapping")
    return alerts


async def read_open_burn_alerts(tenant_id: str) -> list[OpenBurnAlert] | None:
    """The tenant's burn alerts still open, the oldest first: each SLO and severity in the SLO agent's
    ``OPEN_BURN_ALERTS`` whose clear wasn't decided, with its outage key (``dedup_key``), SLO, service, operation,
    type, severity, ``fired_at`` and ``quiet_seconds``, the measured quiet time it has counted toward its clear
    (None while no wait has started, so one that isn't None is waiting to clear). Read from storage, not from an agent's in-process memory, so any process reads
    what the agent last saved, also after a restart. The agent's own state only: what it only records under
    record-only (its would_have: keys) isn't read. None when the state can't be read (storage fails, or the stored
    value isn't a mapping): never take None as all cleared."""
    # Imported here, as zones.py does: storage's repositories read platform/slo modules.
    from agenttel_server.platform.storage import storage

    async def load(agent_id: str, tenant: str, prefix: str) -> Mapping[str, object]:
        # The proxy is read here, inside _read_open's try: storage not set up yet is None too.
        return await storage.load_agent_memory_prefix(agent_id, tenant, prefix)

    return await _read_open(tenant_id, load)


async def open_burn_alert_keys(tenant_id: str) -> set[str] | None:
    """The outage keys (``outage_key``) with a burn alert still open: the services in an outage, by
    ``read_open_burn_alerts``. None when that can't be read."""
    alerts = await read_open_burn_alerts(tenant_id)
    return None if alerts is None else {alert["dedup_key"] for alert in alerts}


async def outage_keys_maybe_open(tenant_id: str, now: datetime) -> set[str] | None:
    """The outage keys an alert can still be open under on a channel that keeps one: the services of the alerts
    still listed, whether or not their clear was decided, and those with a clear within ``RESOLVE_KEPT_FOR``: either's
    resolve may not have got there. None when that can't be read."""
    from agenttel_server.platform.storage import storage

    try:
        opened = open_alerts((await storage.load_agent_memory_prefix(BURN_AGENT, tenant_id, OPEN_BURN_ALERTS)).get(OPEN_BURN_ALERTS))
        kept = await storage.load_agent_memory_prefix(BURN_AGENT, tenant_id, RESOLVE_KEPT_PREFIX)
    except Exception as exc:
        logger.warning("Couldn't read the burn alerts and their last clears (%s)", type(exc).__name__)
        return None
    keys = {
        outage_key(tenant_id, str(alert.get("service") or "")) for severities in opened.values() for alert in severities.values()
    }
    for clear in kept.values():
        entry = clear.get("entry") if isinstance(clear, Mapping) else None
        try:
            recent = now - datetime.fromisoformat(str(clear["cleared_at"])) < RESOLVE_KEPT_FOR if isinstance(entry, Mapping) else False
        except (KeyError, TypeError, ValueError):
            continue
        if recent:
            keys.add(outage_key(tenant_id, str(entry.get("service") or "")))
    return keys


async def burn_alert_clears(tenant_id: str) -> list[BurnClear] | None:
    """When the SLO agent last decided a clear of each of the tenant's burn alerts: its SLO and severity, the
    ``fired_at`` of the alert it ends and the ``cleared_at`` the clear holds (when it was decided, or carried out
    once it was), the oldest first. A consumer that matches the SLO, severity and ``fired_at`` with the alert it
    holds gets the time the burn stopped. Read from storage, the agent's real state only, as
    ``read_open_burn_alerts``. None when it can't be read."""
    from agenttel_server.platform.storage import storage

    async def load(agent_id: str, tenant: str, prefix: str) -> Mapping[str, object]:
        return await storage.load_agent_memory_prefix(agent_id, tenant, prefix)

    return await _read_clears(tenant_id, load)


def burn_alert_fired_data(
    *,
    tenant_id: str,
    slo_id: str,
    slo_name: str,
    service: str,
    operation: str | None,
    slo_type: str,
    severity: str,
    long_window_hours: float,
    short_window_minutes: float,
    long_burn_rate: float,
    short_burn_rate: float,
    burn_rate: float | None,
    budget_remaining: float,
    projected_exhaustion_hours: float | None,
    fired_at: str,
) -> BurnAlertFired:
    return BurnAlertFired(
        slo_id=slo_id,
        slo_name=slo_name,
        service=service,
        operation=operation or "",
        slo_type=slo_type,
        severity=severity,
        long_window_hours=float(long_window_hours),
        short_window_minutes=float(short_window_minutes),
        long_burn_rate=float(long_burn_rate),
        short_burn_rate=float(short_burn_rate),
        burn_rate=None if burn_rate is None else float(burn_rate),
        budget_remaining=float(budget_remaining),
        projected_exhaustion_hours=None if projected_exhaustion_hours is None else float(projected_exhaustion_hours),
        fired_at=fired_at,
        link=slo_link(slo_id),
        dedup_key=outage_key(tenant_id, service),
    )


def burn_cleared_data(
    *,
    tenant_id: str,
    slo_id: str,
    slo_name: str,
    service: str,
    operation: str | None,
    slo_type: str,
    severity: str,
    reason: ClearedReason,
    budget_remaining: float | None,
    fired_at: str,
    cleared_at: str,
    ends_outage: bool,
) -> BurnCleared:
    return BurnCleared(
        slo_id=slo_id,
        slo_name=slo_name,
        service=service,
        operation=operation or "",
        slo_type=slo_type,
        severity=severity,
        reason=reason,
        budget_remaining=None if budget_remaining is None else float(budget_remaining),
        fired_at=fired_at,
        cleared_at=cleared_at,
        link=slo_link(slo_id),
        dedup_key=outage_key(tenant_id, service),
        ends_outage=ends_outage,
    )
