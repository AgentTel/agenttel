"""A deploy hold says when its alert cleared, and what brings the budget back.

    a measurement with no alert firing, after one with one ──▶ slo_budgets.alert_cleared_at
    a spent budget still warming up ──▶ bad ÷ (1 − objective) − requests ──▶ good requests to go
                                    ──▶ at its rate so far, within its first day ──▶ hours to go
    ──▶ the hold (warming_up_holds) ──▶ Ask Agent, the deploy tool, the insights the pages read

Before, "Hold deploys to checkout" went on after the outage was over, with nothing saying that it was or
when the hold could end.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from httpx import AsyncClient

from agenttel_server.agents.error_budget import ErrorBudgetAgent, handlers, service_budgets
from agenttel_server.agents.registry import agent_registry
from agenttel_server.data.storage import storage
from agenttel_server.models.service import Service
from agenttel_server.models.slo import SloBudget, SloDefinition, SloType
from agenttel_server.platform.slo import windows
from agenttel_server.platform.slo.definition import with_definition
from agenttel_server.platform.slo.windows import Counts
from agenttel_server.platform.storage.postgres import _PG_SCHEMA
from agenttel_server.platform.storage.schema import slo_budgets

CRITICAL = {
    "severity": "critical", "threshold": 14.4, "long_window_hours": 1.0, "short_window_minutes": 5.0,
    "long_burn_rate": 66.0, "short_burn_rate": 70.0, "covered": True,
}
SPENT = "Its budget is down to 0% left (measured over 1 hour of 30 days), burning at 66× over the last hour."


def _slo(kind: SloType = SloType.AVAILABILITY, service: str = "items-api") -> SloDefinition:
    target = 0.99 if kind == SloType.AVAILABILITY else 250.0
    return with_definition(SloDefinition(
        id=str(uuid.uuid4()), name="items", service_name=service, operation_name="GET /items/{item_id}",
        slo_type=kind, target=target, window_days=30,
    ), objective=0.99)


def _budget(slo: SloDefinition, **over) -> SloBudget:
    """An hour into its history, 20 bad requests of 860 at 99%: they allow 2,000, so 1,141 good ones to go,
    1 h 20 min at 860 an hour."""
    now = datetime.now(timezone.utc)
    return SloBudget(**{
        "slo_id": slo.id, "budget_remaining": 0.0, "burn_rate": 66.0, "warming_up": True, "bad": 20.0, "total": 860.0,
        "covered_from": now - timedelta(hours=1), "warming_up_until": now + timedelta(hours=23), "computed_at": now,
        **over,
    })


def _hold(budget: SloBudget, slo: SloDefinition):
    return service_budgets.warming_up_holds([slo], {slo.id: budget})[slo.service_name]


# --- the maths -------------------------------------------------------------------------------


@pytest.mark.parametrize(("bad", "total", "objective", "needed"), [
    (20, 860, 0.99, 1141),
    (5, 500, 0.99, 1),  # exactly spent, though 5 ÷ (1 − 0.99) is a hair under 500 as a float
    (5, 501, 0.99, 0),  # some left
    (0, 100, 0.99, 0),
    (100, 100, 0.999, 99_901),  # every request bad
    (2.5, 12.5, 0.95, 38),  # sampling weights
])
def test_requests_to_recover(bad, total, objective, needed):
    assert hasattr(windows, "requests_to_recover")
    assert windows.requests_to_recover(Counts(total=total, bad=bad), objective) == needed
    if needed:
        after = Counts(total=total + needed, bad=bad)
        one_fewer = Counts(total=total + needed - 1, bad=bad)
        assert windows.budget_remaining(after, objective) > 0
        assert windows.budget_remaining(one_fewer, objective) == pytest.approx(0, abs=1e-9)


def test_nothing_to_go_by_with_no_requests():
    assert hasattr(windows, "requests_to_recover")
    assert windows.requests_to_recover(Counts(total=0, bad=0), 0.99) is None
    assert windows.hours_to_serve(100, Counts(total=0, bad=0), timedelta(hours=1)) is None
    assert windows.hours_to_serve(100, Counts(total=50, bad=0), timedelta(0)) is None
    assert windows.hours_to_serve(100, Counts(total=50, bad=0), timedelta(minutes=30)) == 1.0


# --- what the hold carries -------------------------------------------------------------------


def _carries(hold) -> tuple:
    return tuple(getattr(hold, name, "missing") for name in ("alert_cleared_at", "requests_to_recover", "hours_to_recover"))


def test_a_spent_hold_carries_its_recovery():
    slo, cleared = _slo(), datetime.now(timezone.utc) - timedelta(minutes=19)

    assert _carries(_hold(_budget(slo, alert_cleared_at=cleared), slo)) == (cleared, 1141, pytest.approx(1141 / 860, abs=1e-3))


@pytest.mark.parametrize(("over", "carried"), [
    pytest.param({"firing_alert": CRITICAL}, (None, None, None), id="its alert still fires"),
    pytest.param({"firing_alert": CRITICAL, "budget_remaining": 0.4}, (None, None, None), id="budget left"),
    pytest.param({"bad": None, "total": None}, (None, None, None), id="saved with no counts"),
    pytest.param({"burn_rate": None}, (None, 1141, None), id="no requests in the last hour"),
    pytest.param({"covered_from": None}, (None, 1141, None), id="no start to its history"),
    # 860 bad of 860 allow 86,000: 99 hours at its rate, long after its first day
    pytest.param({"bad": 860.0}, (None, 85_141, None), id="not within its first day"),
    # 0.003% left is saved as 0%
    pytest.param({"bad": 299.99, "total": 30_000.0}, (None, 1, pytest.approx(0, abs=1e-3)), id="a hair over 0%"),
])
def test_a_hold_carries_only_what_can_be_said(over, carried):
    slo = _slo()

    assert _carries(_hold(_budget(slo, **over), slo)) == carried


# --- the words -------------------------------------------------------------------------------


@pytest.fixture
def ask(client: AsyncClient, monkeypatch):
    from agenttel_server.config import settings

    monkeypatch.setattr(settings, "llm_api_key", "")
    agent = ErrorBudgetAgent()
    registered_here = agent_registry.get(agent.id) is None
    if registered_here:
        agent_registry.register(agent)

    async def send(message: str) -> str:
        resp = await client.post("/api/chat", json={"message": message})
        assert resp.status_code == 200, resp.text
        return resp.json()["data"]["reply"]

    yield send
    if registered_here:
        agent_registry.unregister(agent.id)


async def _saved(kind: SloType = SloType.AVAILABILITY, *, was_firing: bool = True, **over) -> SloDefinition:
    """A saved SLO whose alert fired, unless not ``was_firing``, and has cleared 19 minutes ago, 20 seconds in."""
    slo = _slo(kind, service=f"items-{uuid.uuid4().hex[:8]}")
    await storage.save_service(Service(name=slo.service_name, tier="standard"))
    await storage.save_slo(slo)
    now = datetime.now(timezone.utc)
    if was_firing:
        for at, alert in ((now - timedelta(minutes=30), CRITICAL), (now - timedelta(minutes=19, seconds=20), None)):
            await storage.save_slo_budget(_budget(slo, computed_at=at, firing_alert=alert))
    await storage.save_slo_budget(_budget(slo, **over))
    return slo


@pytest.mark.parametrize(("kind", "over", "after"), [
    pytest.param(
        SloType.AVAILABILITY, {},
        " The alert cleared 19 minutes ago. Its budget is back above 0% once about 1,200 more requests succeed: "
        "in about 2 hours at its rate so far.", id="availability"),
    pytest.param(
        SloType.LATENCY, {},
        " The alert cleared 19 minutes ago. Its budget is back above 0% once about 1,200 more requests are under "
        "250 ms: in about 2 hours at its rate so far.", id="latency"),
    pytest.param(
        SloType.AVAILABILITY, {"was_firing": False},
        " Its budget is back above 0% once about 1,200 more requests succeed: in about 2 hours at its rate so far.",
        id="no alert has fired"),
    pytest.param(
        SloType.AVAILABILITY, {"was_firing": False, "bad": 860.0},
        " Its budget is back above 0% once about 86,000 more requests succeed.", id="not within its first day"),
])
async def test_ask_agent_says_when_a_hold_could_end(ask, kind, over, after):
    slo = await _saved(kind, **over)

    assert await ask(f"Is it safe to deploy {slo.service_name}?") == f"Hold deploys to {slo.service_name}. {SPENT}{after}"


async def test_ask_agent_adds_nothing_while_the_alert_fires(ask):
    """Guard: a spent budget whose alert still fires reads as before."""
    slo = await _saved(firing_alert=CRITICAL)

    assert await ask(f"Is it safe to deploy {slo.service_name}?") == f"Hold deploys to {slo.service_name}. {SPENT}"


async def test_the_insights_give_the_pages_the_same_figures(ask, client: AsyncClient):
    slo = await _saved()

    insights = (await client.get("/api/agents/error-budget-agent/insights")).json()["data"]

    [hold] = [h for h in insights["warming_up_holds"] if h["service"] == slo.service_name]
    assert (hold.get("requests_to_recover"), hold.get("hours_to_recover")) == (1141, pytest.approx(1.327, abs=1e-2))
    cleared = datetime.fromisoformat(hold["alert_cleared_at"])
    assert timedelta(minutes=19) < datetime.now(timezone.utc) - cleared < timedelta(minutes=20)


async def test_the_deploy_tool_says_it_too():
    slo = await _saved()

    answer = await ErrorBudgetAgent()._handle_can_deploy(_message(slo.service_name))

    assert answer["reason"] == (
        f"{SPENT} The alert cleared 19 minutes ago. Its budget is back above 0% once about 1,200 more requests "
        "succeed: in about 2 hours at its rate so far"
    )


def _message(service: str):
    from agenttel_server.agents.coordinator import AgentMessage

    return AgentMessage(from_agent="test", to_agent="error-budget-agent", query="can_deploy", params={"service": service})


def _said(**over) -> str:
    """hold_recovery's words for a hold with these fields."""
    slo = _slo(SloType.LATENCY if over.pop("latency", False) else SloType.AVAILABILITY)
    fields = {"alert_cleared_at": None, "requests_to_recover": None, "hours_to_recover": None, **over}
    assert hasattr(handlers, "hold_recovery")
    hold = service_budgets.WarmingUpHold(
        service="items-api", slo_id=slo.id, burn_rate=66.0, budget_span=None, threshold_ms=slo.threshold_ms,
        **{"budget_remaining": 0.0, **fields},
    )
    return handlers.hold_recovery(hold, NOW)


NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize(("ago", "words"), [
    (timedelta(seconds=-5), "less than a minute ago"),
    (timedelta(seconds=59), "less than a minute ago"),
    (timedelta(seconds=60), "1 minute ago"),
    (timedelta(minutes=19, seconds=59), "19 minutes ago"),
    (timedelta(minutes=60), "about an hour ago"),
    (timedelta(minutes=119), "about an hour ago"),
    (timedelta(hours=3, minutes=5), "about 3 hours ago"),
])
def test_how_long_ago_the_alert_cleared(ago, words):
    assert _said(alert_cleared_at=NOW - ago) == f"The alert cleared {words}."


# Counted as the pages write them (deployAdvice.test.ts)
@pytest.mark.parametrize(("requests", "availability", "latency"), [
    (1, "1 more request succeeds", "1 more request is under 250 ms"),
    (9, "9 more requests succeed", "9 more requests are under 250 ms"),
    (10, "about 10 more requests succeed", "about 10 more requests are under 250 ms"),
    (47, "about 47 more requests succeed", "about 47 more requests are under 250 ms"),
    (101, "about 110 more requests succeed", "about 110 more requests are under 250 ms"),
    (996, "about 1,000 more requests succeed", "about 1,000 more requests are under 250 ms"),
    (1_200, "about 1,200 more requests succeed", "about 1,200 more requests are under 250 ms"),
    (123_456, "about 130,000 more requests succeed", "about 130,000 more requests are under 250 ms"),
])
def test_how_many_more_requests(requests, availability, latency):
    assert _said(requests_to_recover=requests) == f"Its budget is back above 0% once {availability}."
    assert _said(requests_to_recover=requests, latency=True) == f"Its budget is back above 0% once {latency}."


@pytest.mark.parametrize(("hours", "words"), [
    (0.4, "in under an hour"), (1.0, "in about an hour"), (1.01, "in about 2 hours"), (6.0, "in about 6 hours"),
])
def test_how_long_that_takes(hours, words):
    assert _said(requests_to_recover=5, hours_to_recover=hours) == (
        f"Its budget is back above 0% once 5 more requests succeed: {words} at its rate so far."
    )


def test_a_hold_by_an_alert_alone_ends_with_it():
    assert _said(budget_remaining=0.4) == "The hold ends when the alert clears, unless the budget is spent by then."
    assert _said() == ""


# --- storage ---------------------------------------------------------------------------------


async def _cleared_at(slo: SloDefinition, minute: int, alert: dict | None) -> int | str | None:
    """Save a measurement at 12:``minute``, then the minute the row says its alert cleared at."""
    await storage.save_slo_budget(_budget(slo, computed_at=NOW + timedelta(minutes=minute), firing_alert=alert))
    at = getattr(await storage.get_slo_budget(slo.id), "alert_cleared_at", "missing")
    return at.minute if isinstance(at, datetime) else at


async def test_the_row_keeps_when_its_alert_last_cleared():
    slo = _slo(service=f"items-{uuid.uuid4().hex[:8]}")
    await storage.save_slo(slo)

    assert [await _cleared_at(slo, minute, alert) for minute, alert in (
        (0, None),  # none has fired
        (1, CRITICAL), (2, {**CRITICAL, "severity": "high"}),  # firing, by any row
        (3, None), (4, None),  # cleared, and kept
        (5, CRITICAL),  # again
        (6, None),
    )] == [None, None, None, 3, 3, None, 6]
    assert (await storage.get_all_slo_budgets())[slo.id].alert_cleared_at == NOW + timedelta(minutes=6)


VERSIONS = Path(__file__).resolve().parents[1] / "alembic" / "versions"


def _sql(step: str) -> list[str]:
    """The statements the revision's upgrade or downgrade runs, rendered for PostgreSQL."""
    path = VERSIONS / "023_slo_budget_alert_cleared_at.py"
    spec = importlib.util.spec_from_file_location(f"revision_{uuid.uuid4().hex}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    out = io.StringIO()
    context = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": out})
    with Operations.context(context):
        getattr(module, step)()
    return [s.strip() for s in out.getvalue().split(";\n") if s.strip()]


@contextlib.asynccontextmanager
async def _scratch_schema(pg) -> AsyncIterator:
    """A schema of its own, in a transaction rolled back: nothing shared is touched."""
    async with pg._pool.acquire() as conn:
        transaction = conn.transaction()
        await transaction.start()
        try:
            name = f"scratch_{uuid.uuid4().hex[:10]}"
            await conn.execute(f'CREATE SCHEMA "{name}"')
            await conn.execute(f'SET LOCAL search_path TO "{name}"')
            yield conn, name
        finally:
            await transaction.rollback()


async def _column(conn, schema: str) -> tuple | None:
    row = await conn.fetchrow(
        """SELECT data_type, is_nullable, column_default FROM information_schema.columns
           WHERE table_schema = $1 AND table_name = 'slo_budgets' AND column_name = 'alert_cleared_at'""",
        schema,
    )
    return tuple(row) if row else None


def test_the_revision_follows_022_and_leaves_one_head():
    """Revision 023 on 022, the users' token version, so `alembic upgrade head` has one head to go to."""
    (path,) = VERSIONS.glob("*_slo_budget_alert_cleared_at.py")
    assert path.name == "023_slo_budget_alert_cleared_at.py"
    text = path.read_text()
    assert 'revision: str = "023"' in text and 'down_revision: str | None = "022"' in text
    assert [p.name for p in VERSIONS.glob("023_*.py")] == [path.name]
    assert len(ScriptDirectory(str(VERSIONS.parent)).get_heads()) == 1
    assert "alert_cleared_at" in slo_budgets.c and slo_budgets.c["alert_cleared_at"].nullable


async def test_the_revision_and_the_bootstrap_add_the_same_column(_pg_storage):
    async with _scratch_schema(_pg_storage) as (conn, schema):
        await conn.execute(_PG_SCHEMA)
        assert await _column(conn, schema) == ("text", "YES", None)

        for statement in _sql("downgrade"):
            await conn.execute(statement)
        assert await _column(conn, schema) is None
        for _ in range(2):  # IF NOT EXISTS: a second run changes nothing
            for statement in _sql("upgrade"):
                await conn.execute(statement)
            assert await _column(conn, schema) == ("text", "YES", None)
