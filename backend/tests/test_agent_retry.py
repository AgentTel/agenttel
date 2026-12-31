"""Trying a refused or failed action again (platform/retry.py), and which refusals are final (platform/policy.py
refused_for_good).

No database: the clock is a time each test names, and the memory a dict that holds what JSON can. With a real agent's
memory: test_agent_retry_db.py.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError
from ulid import ULID

from agenttel_server.models.agent import RECORDED_ONLY_STATUS, AgentAction
from agenttel_server.platform import policy as policy_module
from agenttel_server.platform import retry
from agenttel_server.platform.actions import DENIED_RESULT
from agenttel_server.platform.notifications import IN_APP, goes_to_channels
from agenttel_server.platform.policy import (
    PolicyDecision,
    PolicyEngine,
    PolicyRateLimit,
    TenantActionCaps,
    refused_for_good,
)
from agenttel_server.platform.retry import RetryRecord, after_failure, after_refusal, due

AGENT = "slo-agent"
CAPPED = "slo_risk_warning"  # a core type, on the safe list
NOW = datetime(2026, 3, 4, 9, 15, tzinfo=timezone.utc)
SECOND = timedelta(seconds=1)
HOUR = timedelta(hours=1)
CYCLE = timedelta(seconds=60)


class Clock:
    """Seconds, moved by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FakeMemory:
    """An agent's memory, holding what the database would: JSON. ``rows`` outlives it, as the table does a restart."""

    def __init__(self, rows: dict[str, str] | None = None) -> None:
        self.rows = {} if rows is None else rows

    def get(self, key: str, default: object = None) -> object:
        return json.loads(self.rows[key]) if key in self.rows else default

    async def set(self, key: str, value: object) -> None:
        self.rows[key] = json.dumps(value)

    def keys_with_prefix(self, prefix: str) -> list[str]:
        return [key for key in self.rows if key.startswith(prefix)]


def an_action(action_type: str = CAPPED, *, status: str = "pending", result: str | None = None) -> AgentAction:
    return AgentAction(
        id=str(ULID()), agent_id=AGENT, action_type=action_type, description="Checkout is at risk", tenant_id="t1",
        status=status, result=result,
    )


def refused(action_type: str = CAPPED) -> AgentAction:
    """As the gate returns one the policy refused, denied or rate-limited."""
    return an_action(action_type, status="denied", result=DENIED_RESULT)


def failed(action_type: str = CAPPED) -> AgentAction:
    return an_action(action_type, status="failed", result="no answer")


def a_record(**changes: object) -> RetryRecord:
    values: dict[str, object] = {
        "kind": "refused", "first_at": NOW, "last_at": NOW, "tries": 1, "next_at": NOW + HOUR, "action_type": CAPPED,
        "about": "Checkout is at risk",
    }
    return RetryRecord(**{**values, **changes})


@pytest.fixture
def engine(monkeypatch) -> PolicyEngine:
    """An engine of the test's own, as the process's one."""
    own = PolicyEngine()
    monkeypatch.setattr(policy_module, "policy_engine", own)
    return own


def _deny_list(engine: PolicyEngine) -> str:
    return "drop_data"


def _deny_list_beats_an_override(engine: PolicyEngine) -> str:
    engine.set_override("drop_data", PolicyDecision.AUTO_APPROVE)
    return "drop_data"


def _on_no_list(engine: PolicyEngine) -> str:
    return "a_type_on_no_list"


def _override_says_deny(engine: PolicyEngine) -> str:
    engine.set_override(CAPPED, PolicyDecision.DENY)
    return CAPPED


def _override_says_rate_limited(engine: PolicyEngine) -> str:
    engine.set_override(CAPPED, PolicyDecision.RATE_LIMITED)
    return CAPPED


def _full_cap(engine: PolicyEngine) -> str:
    engine.set_tenant_caps(TenantActionCaps({CAPPED: 1}, clock=Clock()))
    assert engine.evaluate(an_action(), "auto-approve") == PolicyDecision.AUTO_APPROVE
    return CAPPED


def _full_cap_on_a_type_only_an_override_decides(engine: PolicyEngine) -> str:
    engine.set_override("a_type_on_no_list", PolicyDecision.AUTO_APPROVE)
    engine.set_tenant_caps(TenantActionCaps({"a_type_on_no_list": 1}, clock=Clock()))
    assert engine.evaluate(an_action("a_type_on_no_list"), "auto-approve") == PolicyDecision.AUTO_APPROVE
    return "a_type_on_no_list"


def _sliding_window(engine: PolicyEngine) -> str:
    engine.set_rate_limit(max_actions=1, window_seconds=3600)
    assert engine.evaluate(an_action(), "auto-approve") == PolicyDecision.AUTO_APPROVE
    return CAPPED


def _per_key_limit(engine: PolicyEngine) -> str:
    engine.add_rate_limit(PolicyRateLimit(agent_id=AGENT, action_type=CAPPED, max_per_hour=1, current_hour_count=1))
    return CAPPED


@pytest.mark.parametrize("agent_policy", ["auto-approve", "require-approval"])
@pytest.mark.parametrize(
    ("refusal", "decision"),
    [
        (_deny_list, PolicyDecision.DENY),
        (_deny_list_beats_an_override, PolicyDecision.DENY),
        (_on_no_list, PolicyDecision.DENY),
        (_override_says_deny, PolicyDecision.DENY),
        (_override_says_rate_limited, PolicyDecision.RATE_LIMITED),
        (_full_cap, PolicyDecision.RATE_LIMITED),
        (_full_cap_on_a_type_only_an_override_decides, PolicyDecision.RATE_LIMITED),
        (_sliding_window, PolicyDecision.RATE_LIMITED),
        (_per_key_limit, PolicyDecision.RATE_LIMITED),
    ],
)
def test_a_refusal_is_for_good_exactly_when_the_engine_denies_it(engine, refusal, decision, agent_policy):
    action_type = refusal(engine)
    assert engine.evaluate_full(an_action(action_type), agent_policy).decision == decision.value
    assert refused_for_good(action_type) is (decision == PolicyDecision.DENY)


@pytest.mark.parametrize("action_type", sorted(
    policy_module.SAFE_ACTIONS | policy_module.APPROVAL_REQUIRED | policy_module.FOLLOWS_AGENT_POLICY
    | policy_module.DENIED_ACTIONS,
))
def test_every_core_type_reads_as_the_engine_decides_it(engine, action_type):
    denied = engine.evaluate(an_action(action_type), "auto-approve") == PolicyDecision.DENY
    assert refused_for_good(action_type) is denied


def test_a_type_whose_override_says_deny_is_refused_for_good_also_while_its_cap_refuses_it(engine):
    """The engine checks the cap first, so it answers rate-limited; once the cap empties it would deny it."""
    _full_cap(engine)
    engine.set_override(CAPPED, PolicyDecision.DENY)
    assert engine.evaluate(an_action(), "auto-approve") == PolicyDecision.RATE_LIMITED
    assert refused_for_good(CAPPED)


@pytest.mark.parametrize(
    "decision", [PolicyDecision.AUTO_APPROVE, PolicyDecision.REQUIRE_APPROVAL, PolicyDecision.RECORD_ONLY],
)
def test_an_override_that_refuses_nothing_is_not_for_good(engine, decision):
    engine.set_override("a_type_on_no_list", decision)
    assert engine.evaluate(an_action("a_type_on_no_list"), "auto-approve") == decision
    assert not refused_for_good("a_type_on_no_list")


def test_a_type_a_plugin_registers_is_not_refused_for_good(engine, monkeypatch):
    monkeypatch.setattr(policy_module, "_plugin_safe", set())
    assert refused_for_good("mute_it")
    policy_module.register_action_policy(safe=["mute_it"])
    assert not refused_for_good("mute_it")


def test_asking_whether_a_refusal_is_for_good_takes_no_slot(engine):
    engine.set_tenant_caps(TenantActionCaps({CAPPED: 1}, clock=Clock()))
    for _ in range(5):
        assert not refused_for_good(CAPPED)
    assert engine.evaluate(an_action(), "auto-approve") == PolicyDecision.AUTO_APPROVE


# When a refused action is due again


@pytest.mark.parametrize("window_seconds", [3600, 600])
def test_a_refused_action_is_due_once_the_caps_window_has_passed_and_never_before(engine, window_seconds):
    engine.set_tenant_caps(TenantActionCaps({CAPPED: 1}, window_seconds=window_seconds, clock=Clock()))
    record = after_refusal(None, refused(), NOW)
    assert not [s for s in range(window_seconds) if due(record, NOW + s * SECOND)]
    assert not due(record, NOW + timedelta(seconds=window_seconds, microseconds=-1))
    assert due(record, NOW + timedelta(seconds=window_seconds))
    assert due(record, NOW + timedelta(days=3))


def test_with_no_caps_set_a_refused_action_waits_an_hour(engine):
    record = after_refusal(None, refused(), NOW)
    assert record.next_at == NOW + HOUR


def test_when_it_is_due_the_slots_that_refused_it_are_free(engine):
    """The engine itself lets it through at the time the record says."""
    clock = Clock()
    engine.set_tenant_caps(TenantActionCaps({CAPPED: 2}, clock=clock))
    decisions = [engine.evaluate(an_action(), "auto-approve") for _ in range(3)]
    assert decisions[-1] == PolicyDecision.RATE_LIMITED
    record = after_refusal(None, refused(), NOW)
    clock.now += (record.next_at - NOW).total_seconds()
    assert engine.evaluate(an_action(), "auto-approve") == PolicyDecision.AUTO_APPROVE


def test_working_out_the_next_try_takes_no_slot(engine):
    engine.set_tenant_caps(TenantActionCaps({CAPPED: 1}, clock=Clock()))
    for _ in range(5):
        due(after_refusal(None, refused(), NOW), NOW + HOUR)
    assert engine.evaluate(an_action(), "auto-approve") == PolicyDecision.AUTO_APPROVE


def test_each_refusal_in_a_row_waits_the_window_again(engine):
    first = after_refusal(None, refused(), NOW)
    second = after_refusal(first, refused(), NOW + HOUR)
    assert (second.tries, second.first_at, second.last_at) == (2, NOW, NOW + HOUR)
    assert second.next_at == NOW + 2 * HOUR


@pytest.mark.parametrize("refusal", [_deny_list, _on_no_list, _override_says_deny])
def test_an_action_refused_for_good_is_never_due_again(engine, refusal):
    action_type = refusal(engine)
    for before in (None, a_record(action_type=action_type)):
        record = after_refusal(before, refused(action_type), NOW)
        assert record is None
        assert not due(record, NOW + timedelta(days=30))


@pytest.mark.parametrize(
    ("status", "result"),
    [
        (RECORDED_ONLY_STATUS, "Recorded only"),
        ("pending_approval", "Approval request a1 created, awaiting human review"),
        ("executed", "done"),
        ("denied", "The freeze isn't on"),  # the agent's own check, before policy
        ("denied", None),
    ],
)
def test_only_a_refusal_by_the_policy_starts_or_changes_a_record(engine, status, result):
    action = an_action(status=status, result=result)
    assert after_refusal(None, action, NOW) is None
    record = a_record()
    assert after_refusal(record, action, NOW + HOUR) is record


async def test_a_refusal_before_policy_starts_no_record(engine, monkeypatch):
    """With the status and result the gate gives the action, not ones written here."""
    from agenttel_server.platform import actions
    from agenttel_server.platform.audit import audit_logger

    async def no_row(**_: object) -> None:
        return None

    class Agent:
        id = AGENT

    monkeypatch.setattr(audit_logger, "log_action", no_row)
    why = actions.RefusedBeforePolicy(
        status="denied", result="There's nothing to lift", description="Nothing to lift", output_data={},
    )
    action = await actions._write_refused_before_policy(Agent(), an_action(), why)
    assert action.status == "denied"
    assert after_refusal(None, action, NOW) is None


# When a failed action is due again


def test_a_failed_action_waits_longer_each_time_up_to_half_an_hour():
    record, waits = None, []
    for _ in range(8):
        record = after_failure(record, failed(), NOW, cycle_started=NOW, cycle=CYCLE)
        waits.append(record.next_at - NOW)
    assert waits[:5] == [n * CYCLE for n in (1, 2, 4, 8, 16)]
    assert waits[5:] == [timedelta(minutes=30)] * 3
    assert not due(record, NOW + timedelta(minutes=30) - SECOND)
    assert due(record, NOW + timedelta(minutes=30))


async def test_once_a_try_works_the_next_failure_starts_at_one_cycle_again():
    memory = FakeMemory()
    record = None
    for _ in range(4):
        record = after_failure(record, failed(), NOW, cycle_started=NOW, cycle=CYCLE)
    await retry.save(memory, "budget:checkout", record)
    await retry.clear(memory, "budget:checkout")
    again = after_failure(await retry.load(memory, "budget:checkout"), failed(), NOW, cycle_started=NOW, cycle=CYCLE)
    assert (again.tries, again.next_at) == (1, NOW + CYCLE)


async def cycles_with_a_try(lateness: timedelta, failing_at: timedelta, reading_due_at: timedelta) -> list[int]:
    """The cycles in which an action that always fails is tried, over four hours of them. Each cycle starts
    ``lateness`` more than a cycle after the one before (the scheduler never starts one early), reads ``due``
    ``reading_due_at`` in, and the action fails ``failing_at`` in. The record goes through memory between cycles."""
    memory, started, tried = FakeMemory(), NOW, []
    for cycle in range(4 * 60):
        record = await retry.load(memory, "budget:checkout")
        if record is None or due(record, started + reading_due_at):
            tried.append(cycle)
            record = after_failure(record, failed(), started + failing_at, cycle_started=started, cycle=CYCLE)
            assert not due(record, started + CYCLE - timedelta(milliseconds=1))  # never in the cycle it failed in
            await retry.save(memory, "budget:checkout", record)
        started += CYCLE + lateness
    return tried


@pytest.mark.parametrize("failing_at", [SECOND, 12 * SECOND, 59 * SECOND])
@pytest.mark.parametrize("lateness", [timedelta(0), timedelta(milliseconds=200), SECOND])
async def test_a_failure_anywhere_in_a_cycle_is_tried_1_2_4_8_16_cycles_later_then_each_half_hour(failing_at, lateness):
    tried = await cycles_with_a_try(lateness, failing_at, reading_due_at=timedelta(milliseconds=300))
    assert tried[:7] == [0, 1, 3, 7, 15, 31, 61]
    assert {later - earlier for earlier, later in zip(tried[5:], tried[6:])} == {30}


def test_a_failure_late_in_a_cycle_is_due_when_the_next_cycle_reads_it():
    record = after_failure(None, failed(), NOW + 50 * SECOND, cycle_started=NOW, cycle=CYCLE)
    assert not due(record, NOW + 59 * SECOND)  # the same cycle, after the failure
    assert due(record, NOW + CYCLE + timedelta(milliseconds=300))  # the next one, as it starts
    assert record.last_at == record.first_at == NOW + 50 * SECOND


def test_a_capped_wait_is_half_an_hour_from_the_cycle_that_failed():
    record = after_failure(a_record(kind="failed", tries=10), failed(), NOW + 40 * SECOND, cycle_started=NOW, cycle=CYCLE)
    assert record.next_at == NOW + timedelta(minutes=30)


def test_a_cycle_that_begins_after_its_failure_is_refused():
    with pytest.raises(ValueError, match="cycle_started"):
        after_failure(None, failed(), NOW, cycle_started=NOW + SECOND, cycle=CYCLE)


def test_a_refusal_late_in_a_cycle_still_waits_the_whole_window_from_the_gate(engine):
    """Unlike a failure, a refusal's window runs from after the gate: the cycle's start would try too soon."""
    record = after_refusal(None, refused(), NOW + 50 * SECOND)
    assert not due(record, NOW + HOUR + timedelta(milliseconds=300))
    assert due(record, NOW + 50 * SECOND + HOUR)


def test_failing_for_weeks_still_waits_half_an_hour():
    record = a_record(kind="failed", tries=5000)
    assert after_failure(record, failed(), NOW, cycle_started=NOW, cycle=timedelta(days=1)).next_at == NOW + timedelta(minutes=30)
    assert after_failure(record, failed(), NOW, cycle_started=NOW, cycle=CYCLE).next_at == NOW + timedelta(minutes=30)


def test_a_refusal_after_failures_starts_a_new_count_and_the_other_way_round(engine):
    day_ago = NOW - timedelta(days=1)
    now_refused = after_refusal(a_record(kind="failed", first_at=day_ago, tries=6), refused(), NOW)
    assert (now_refused.kind, now_refused.tries, now_refused.first_at) == ("refused", 1, NOW)
    now_failed = after_failure(a_record(first_at=day_ago, tries=6, told_at=NOW), failed(), NOW, cycle_started=NOW, cycle=CYCLE)
    assert (now_failed.kind, now_failed.tries, now_failed.first_at) == ("failed", 1, NOW)
    assert now_failed.next_at == NOW + CYCLE
    assert now_failed.told_at is None


def test_another_type_under_the_same_key_starts_a_new_count(engine):
    record = after_refusal(a_record(first_at=NOW - timedelta(days=1), tries=6), refused("budget_warning"), NOW)
    assert (record.action_type, record.tries, record.first_at) == ("budget_warning", 1, NOW)


# Keeping the record


async def test_a_record_survives_a_restart(engine):
    memory = FakeMemory()
    record = after_refusal(None, refused(), NOW)
    await retry.save(memory, "budget:checkout", record)
    after_restart = await retry.load(FakeMemory(memory.rows), "budget:checkout")
    assert after_restart == record
    assert after_restart.next_at == NOW + HOUR
    assert memory.keys_with_prefix("retry_") == ["retry_budget:checkout"]


async def test_times_are_saved_as_iso_text_in_utc(engine):
    memory = FakeMemory()
    in_india = NOW.astimezone(timezone(timedelta(hours=5, minutes=30)))
    await retry.save(memory, "k", after_refusal(None, refused(), in_india))
    stored = memory.get("retry_k")
    assert stored["first_at"] == stored["last_at"] == "2026-03-04T09:15:00Z"
    assert stored["next_at"] == "2026-03-04T10:15:00Z"
    assert datetime.fromisoformat(stored["next_at"]).utcoffset() == timedelta(0)


def test_a_time_with_no_zone_is_refused(engine):
    with pytest.raises(ValidationError):
        after_refusal(None, refused(), NOW.replace(tzinfo=None))


async def test_a_key_with_no_record_loads_as_none_and_clearing_it_writes_nothing():
    memory = FakeMemory()
    assert await retry.load(memory, "k") is None
    await retry.clear(memory, "k")
    assert memory.rows == {}


async def test_a_record_that_cant_be_read_starts_again(caplog):
    memory = FakeMemory({"retry_k": json.dumps({"kind": "paused"})})
    assert await retry.load(memory, "k") is None
    assert "Can't read the retry record k" in caplog.text


# When a person is told that it's still refused


async def test_the_tries_go_on_as_before_once_a_person_is_told(engine):
    told = a_record(first_at=NOW - timedelta(hours=24), tries=25, told_at=NOW)
    record = after_refusal(told, refused(), NOW)
    assert (record.next_at, record.told_at, record.tries) == (NOW + HOUR, NOW, 26)


@pytest.fixture
def sent(monkeypatch) -> list:
    """The notices handed to send_alert, instead of sent."""
    notices: list = []

    async def send_alert(alert, *, recipient, event_type, every_channel=False):
        assert not every_channel
        notices.append(alert)

    monkeypatch.setattr(retry.notification_service, "send_alert", send_alert)
    return notices


async def _saved(memory: FakeMemory, **changes: object) -> RetryRecord:
    record = a_record(**changes)
    await retry.save(memory, "k", record)
    return record


async def test_a_person_is_told_once_after_24_hours_and_not_again_after_a_restart(sent):
    memory = FakeMemory()
    record = await _saved(memory)
    a_day = timedelta(hours=24)
    assert await retry.tell_if_refused_too_long(memory, "k", record, NOW + a_day - SECOND, agent_id=AGENT) == record
    assert sent == []
    told = await retry.tell_if_refused_too_long(memory, "k", record, NOW + a_day, agent_id=AGENT)
    assert len(sent) == 1
    assert told.told_at == NOW + a_day
    await retry.tell_if_refused_too_long(memory, "k", told, NOW + a_day + HOUR, agent_id=AGENT)
    restarted = FakeMemory(memory.rows)
    await retry.tell_if_refused_too_long(
        restarted, "k", await retry.load(restarted, "k"), NOW + 3 * a_day, agent_id=AGENT,
    )
    assert len(sent) == 1


async def test_an_action_that_keeps_failing_is_not_said_to_be_refused(sent):
    memory = FakeMemory()
    record = await _saved(memory, kind="failed", first_at=NOW - timedelta(days=3))
    assert await retry.tell_if_refused_too_long(memory, "k", record, NOW, agent_id=AGENT) == record
    assert sent == []


async def test_a_record_cleared_meanwhile_is_not_told_about_or_brought_back(sent):
    memory = FakeMemory()
    record = await _saved(memory)
    await retry.clear(memory, "k")
    assert await retry.tell_if_refused_too_long(memory, "k", record, NOW + timedelta(hours=24), agent_id=AGENT) is None
    assert sent == []
    assert await retry.load(memory, "k") is None


async def test_an_old_copy_of_the_record_tells_nobody_again(sent):
    memory = FakeMemory()
    record = await _saved(memory)
    at = NOW + timedelta(hours=24)
    told = await retry.tell_if_refused_too_long(memory, "k", record, at, agent_id=AGENT)
    assert await retry.tell_if_refused_too_long(memory, "k", record, at + HOUR, agent_id=AGENT) == told
    assert len(sent) == 1


async def test_when_told_cant_be_saved_nothing_is_sent_and_the_next_look_sends_it(sent, caplog):
    """The agent's memory keeps its own copy of what it couldn't write, as AgentMemory.set does."""

    class DownOnce(FakeMemory):
        down = False

        async def set(self, key: str, value: object) -> None:
            await super().set(key, value)
            if self.down:
                raise ConnectionError

    memory = DownOnce()
    record = await _saved(memory)
    memory.down = True
    at = NOW + timedelta(hours=24)
    assert await retry.tell_if_refused_too_long(memory, "k", record, at, agent_id=AGENT) == record
    assert sent == []
    assert "ConnectionError" in caplog.text
    memory.down = False
    await retry.tell_if_refused_too_long(memory, "k", record, at + HOUR, agent_id=AGENT)
    assert len(sent) == 1


async def test_told_is_saved_before_the_notice_goes_so_a_process_killed_while_sending_sends_no_second(monkeypatch):
    memory = FakeMemory()
    record = await _saved(memory)
    sends: list[object] = []

    async def killed(alert, **_: object) -> None:
        sends.append((await retry.load(memory, "k")).told_at)
        raise KeyboardInterrupt  # past everything here that cleans up, as a kill is

    monkeypatch.setattr(retry.notification_service, "send_alert", killed)
    at = NOW + timedelta(hours=24)
    with pytest.raises(KeyboardInterrupt):
        await retry.tell_if_refused_too_long(memory, "k", record, at, agent_id=AGENT)
    assert sends == [at]
    restarted = FakeMemory(memory.rows)
    await retry.tell_if_refused_too_long(
        restarted, "k", await retry.load(restarted, "k"), at + HOUR, agent_id=AGENT,
    )
    assert len(sends) == 1


async def test_channels_that_cant_be_read_dont_stop_the_cycle(monkeypatch, caplog):
    async def fails(alert, **_: object) -> None:
        raise RuntimeError("no channels")

    monkeypatch.setattr(retry.notification_service, "send_alert", fails)
    memory = FakeMemory()
    record = await _saved(memory)
    await retry.tell_if_refused_too_long(memory, "k", record, NOW + timedelta(hours=24), agent_id=AGENT)
    assert "RuntimeError" in caplog.text


async def test_a_notice_the_bell_didnt_take_is_sent_at_the_next_look(sent):
    memory = FakeMemory()
    record = await _saved(memory)
    at = NOW + timedelta(hours=24)
    await retry.tell_if_refused_too_long(memory, "k", record, at, agent_id=AGENT)
    await sent[0].not_sent(IN_APP)
    await retry.tell_if_refused_too_long(memory, "k", await retry.load(memory, "k"), at + HOUR, agent_id=AGENT)
    assert len(sent) == 2


@pytest.mark.parametrize("why", [asyncio.CancelledError, RuntimeError])
async def test_a_send_that_is_cancelled_or_fails_leaves_the_notice_owed(monkeypatch, why):
    """Through the real send_alert: only the bell's own write and the tenant's channels are stood in for."""

    async def not_written(*_: object, **__: object) -> None:
        raise why

    async def no_channels() -> list:
        return []

    monkeypatch.setattr(retry.notification_service, "_send", not_written)
    monkeypatch.setattr(retry.notification_service, "channels_on", no_channels)
    memory = FakeMemory()
    record = await _saved(memory)
    with contextlib.suppress(asyncio.CancelledError):
        await retry.tell_if_refused_too_long(memory, "k", record, NOW + timedelta(hours=24), agent_id=AGENT)
    assert await retry.load(memory, "k") == record


async def test_the_notice_is_wanted_only_while_the_same_refusals_go_on(sent, engine):
    memory = FakeMemory()
    record = await _saved(memory)
    told = await retry.tell_if_refused_too_long(memory, "k", record, NOW + timedelta(hours=24), agent_id=AGENT)
    notice = sent[0]
    await retry.save(memory, "k", after_refusal(told, refused(), NOW + timedelta(hours=25)))
    assert await notice.still_wanted(IN_APP) and await notice.taken(IN_APP)
    await retry.clear(memory, "k")
    assert not await notice.still_wanted(IN_APP) and not await notice.taken(IN_APP)
    await retry.save(memory, "k", after_refusal(None, refused(), NOW + timedelta(days=2)))
    assert not await notice.still_wanted(IN_APP)
    await notice.not_sent(IN_APP)  # a later record isn't this notice's to change
    assert (await retry.load(memory, "k")).first_at == NOW + timedelta(days=2)


# What the notice says


@pytest.mark.parametrize(
    ("action_type", "words"),
    [(CAPPED, "warn that an SLO is at risk"), ("a_type_on_no_list", "a type on no list")],
)
async def test_the_notice_says_who_what_and_since_when_in_the_agreed_words(sent, monkeypatch, action_type, words):
    monkeypatch.setitem(retry.REGISTERED_NAMES, AGENT, "SLO Agent")
    memory = FakeMemory()
    record = await _saved(memory, action_type=action_type)
    await retry.tell_if_refused_too_long(memory, "k", record, NOW + timedelta(hours=24), agent_id=AGENT)
    alert = sent[0].owed(IN_APP)
    assert alert.subject == "SLO agent has had an action refused for 24 hours"
    assert alert.body == (
        f"It has tried to {words} since 4 Mar 2026, 09:15 UTC. Each try was over the policy's hourly cap. "
        "It keeps trying once an hour. To let it through, raise the cap in AGENT_ACTION_CAPS."
    )
    assert (alert.severity, alert.link) == ("medium", "/agents/slo-agent")
    assert not goes_to_channels(alert.severity)
