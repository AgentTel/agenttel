"""Tests for the async background task queue."""

from __future__ import annotations

import asyncio
import json

import pytest

from agenttel_server.core.task_queue import TaskQueue, TaskRecord, TaskStatus
from agenttel_server.data.storage import storage
from agenttel_server.platform import task_queue as task_queue_module

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _make_queue(
    max_workers: int = 3,
    default_timeout: float = 300.0,
) -> TaskQueue:
    """Create and initialize a fresh TaskQueue against the in-memory DB."""
    tq = TaskQueue(max_workers=max_workers, default_timeout=default_timeout)
    await tq.initialize(storage.db)
    return tq


async def _wait_for(tq: TaskQueue, task_id: str, status: TaskStatus, *, any_tenant: bool = False) -> None:
    """Poll until the task reaches ``status``, for up to 10 s (a loaded CI runner can be slow)."""
    deadline = asyncio.get_running_loop().time() + 10.0
    while asyncio.get_running_loop().time() < deadline:
        task = await tq.get_task(task_id, any_tenant=any_tenant)
        if task and task.status == status:
            return
        await asyncio.sleep(0.05)


async def _simple_handler(
    task_id: str,
    params: dict,
    update_progress,
) -> dict:
    """A trivial handler that returns params as result."""
    return {"echo": params}


async def _slow_handler(
    task_id: str,
    params: dict,
    update_progress,
) -> dict:
    """Handler that takes a while to complete."""
    duration = params.get("duration", 1.0)
    await asyncio.sleep(duration)
    return {"slept": duration}


async def _progress_handler(
    task_id: str,
    params: dict,
    update_progress,
) -> dict:
    """Handler that reports progress at multiple stages."""
    steps = params.get("steps", 4)
    for i in range(steps):
        await update_progress((i + 1) / steps)
        await asyncio.sleep(0.001)
    return {"steps": steps}


async def _failing_handler(
    task_id: str,
    params: dict,
    update_progress,
) -> dict:
    """Handler that always raises."""
    raise ValueError("intentional failure")


async def _cancellation_aware_handler(
    task_id: str,
    params: dict,
    update_progress,
) -> dict:
    """Handler that sleeps long enough to be cancelled."""
    await asyncio.sleep(60)
    return {}


# ---------------------------------------------------------------------------
# Tests — Task submission
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_submit_creates_pending_task():
    tq = await _make_queue()
    tq.register_handler("test", _simple_handler)
    record = await tq.submit("test", {"key": "value"})

    assert record.id is not None
    assert record.task_type == "test"
    assert record.status == TaskStatus.PENDING
    assert record.params == {"key": "value"}
    assert record.progress == 0.0
    assert record.created_at is not None


@pytest.mark.asyncio
async def test_submit_persists_to_db():
    tq = await _make_queue()
    tq.register_handler("test", _simple_handler)
    record = await tq.submit("test", {"x": 1})

    # Read directly from DB
    async with storage.db.execute(
        "SELECT * FROM tasks WHERE id = ?", (record.id,)
    ) as cur:
        row = await cur.fetchone()

    assert row is not None
    assert row["task_type"] == "test"
    assert row["status"] == "pending"
    assert json.loads(row["params"]) == {"x": 1}


@pytest.mark.asyncio
async def test_submit_generates_unique_ids():
    tq = await _make_queue()
    tq.register_handler("test", _simple_handler)
    ids = set()
    for _ in range(20):
        record = await tq.submit("test")
        ids.add(record.id)
    assert len(ids) == 20


@pytest.mark.asyncio
async def test_submit_default_params():
    tq = await _make_queue()
    tq.register_handler("test", _simple_handler)
    record = await tq.submit("test")
    assert record.params == {}


# ---------------------------------------------------------------------------
# Tests — Task retrieval
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_task_returns_record():
    tq = await _make_queue()
    tq.register_handler("test", _simple_handler)
    submitted = await tq.submit("test", {"a": 1})
    fetched = await tq.get_task(submitted.id)

    assert fetched is not None
    assert fetched.id == submitted.id
    assert fetched.task_type == "test"


@pytest.mark.asyncio
async def test_get_task_not_found():
    tq = await _make_queue()
    result = await tq.get_task("nonexistent-id")
    assert result is None


# ---------------------------------------------------------------------------
# Tests — Worker execution
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_worker_picks_up_and_executes_task():
    tq = await _make_queue()
    tq.register_handler("test", _simple_handler)
    record = await tq.submit("test", {"msg": "hello"})

    await tq.start()
    # Give the worker time to process
    await _wait_for(tq, record.id, TaskStatus.COMPLETED)
    await tq.stop()

    task = await tq.get_task(record.id)
    assert task is not None
    assert task.status == TaskStatus.COMPLETED
    assert task.result == {"echo": {"msg": "hello"}}
    assert task.completed_at is not None
    assert task.progress == 1.0


@pytest.mark.asyncio
async def test_handler_receives_correct_params():
    received = {}

    async def capture_handler(task_id, params, update_progress):
        received["task_id"] = task_id
        received["params"] = params
        return {"captured": True}

    tq = await _make_queue()
    tq.register_handler("capture", capture_handler)
    record = await tq.submit("capture", {"data": [1, 2, 3]})

    await tq.start()
    await _wait_for(tq, record.id, TaskStatus.COMPLETED)
    await tq.stop()

    assert received["task_id"] == record.id
    assert received["params"] == {"data": [1, 2, 3]}


@pytest.mark.asyncio
async def test_progress_updates_work():
    tq = await _make_queue()
    tq.register_handler("progress", _progress_handler)
    record = await tq.submit("progress", {"steps": 4})

    await tq.start()
    await _wait_for(tq, record.id, TaskStatus.COMPLETED)
    await tq.stop()

    task = await tq.get_task(record.id)
    assert task is not None
    assert task.status == TaskStatus.COMPLETED
    assert task.progress == 1.0
    assert task.result == {"steps": 4}


@pytest.mark.asyncio
async def test_task_completion_stores_result():
    tq = await _make_queue()
    tq.register_handler("test", _simple_handler)
    record = await tq.submit("test", {"value": 42})

    await tq.start()
    await _wait_for(tq, record.id, TaskStatus.COMPLETED)
    await tq.stop()

    task = await tq.get_task(record.id)
    assert task is not None
    assert task.result == {"echo": {"value": 42}}
    assert task.started_at is not None
    assert task.completed_at is not None


@pytest.mark.asyncio
async def test_failed_task_stores_error():
    tq = await _make_queue()
    tq.register_handler("fail", _failing_handler)
    record = await tq.submit("fail")

    await tq.start()
    await _wait_for(tq, record.id, TaskStatus.FAILED)
    await tq.stop()

    task = await tq.get_task(record.id)
    assert task is not None
    assert task.status == TaskStatus.FAILED
    assert task.error is not None
    assert "intentional failure" in task.error
    assert task.completed_at is not None


@pytest.mark.asyncio
async def test_no_handler_fails_task():
    tq = await _make_queue()
    # Do NOT register any handler
    record = await tq.submit("unknown_type")

    await tq.start()
    await _wait_for(tq, record.id, TaskStatus.FAILED)
    await tq.stop()

    task = await tq.get_task(record.id)
    assert task is not None
    assert task.status == TaskStatus.FAILED
    assert "No handler" in task.error


# ---------------------------------------------------------------------------
# Tests — Cancellation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancel_pending_task():
    tq = await _make_queue()
    tq.register_handler("test", _cancellation_aware_handler)
    record = await tq.submit("test")

    # Cancel before worker picks it up
    cancelled = await tq.cancel_task(record.id)
    assert cancelled is True

    task = await tq.get_task(record.id)
    assert task is not None
    assert task.status == TaskStatus.CANCELLED


@pytest.mark.asyncio
async def test_cancel_prevents_execution():
    executed = {"count": 0}

    async def counting_handler(task_id, params, update_progress):
        executed["count"] += 1
        return {}

    tq = await _make_queue()
    tq.register_handler("count", counting_handler)
    record = await tq.submit("count")

    # Cancel immediately
    await tq.cancel_task(record.id)

    await tq.start()
    await asyncio.sleep(0.5)
    await tq.stop()

    assert executed["count"] == 0


@pytest.mark.asyncio
async def test_cancel_completed_task_returns_false():
    tq = await _make_queue()
    tq.register_handler("test", _simple_handler)
    record = await tq.submit("test")

    await tq.start()
    await _wait_for(tq, record.id, TaskStatus.COMPLETED)
    await tq.stop()

    # Try to cancel a completed task
    cancelled = await tq.cancel_task(record.id)
    assert cancelled is False


@pytest.mark.asyncio
async def test_cancel_nonexistent_task():
    tq = await _make_queue()
    cancelled = await tq.cancel_task("does-not-exist")
    assert cancelled is False


# ---------------------------------------------------------------------------
# Tests — Concurrency control (semaphore)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrency_limit():
    """Verify that no more than max_workers tasks run simultaneously."""
    max_concurrent = {"value": 0}
    current_running = {"value": 0}
    lock = asyncio.Lock()

    async def concurrency_handler(task_id, params, update_progress):
        async with lock:
            current_running["value"] += 1
            if current_running["value"] > max_concurrent["value"]:
                max_concurrent["value"] = current_running["value"]
        await asyncio.sleep(0.1)
        async with lock:
            current_running["value"] -= 1
        return {}

    tq = await _make_queue(max_workers=2)
    tq.register_handler("conc", concurrency_handler)

    # Submit more tasks than max_workers
    for _ in range(6):
        await tq.submit("conc")

    await tq.start()
    # Wait for all tasks to complete
    for _ in range(200):  # up to 10 s
        await asyncio.sleep(0.05)
        tasks = await tq.list_tasks(status="pending")
        running = await tq.list_tasks(status="running")
        if len(tasks) == 0 and len(running) == 0:
            break
    await tq.stop()

    # max concurrent should never exceed 2
    assert max_concurrent["value"] <= 2


# ---------------------------------------------------------------------------
# Tests — Task timeout
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_task_timeout():
    tq = await _make_queue(default_timeout=0.2)
    tq.register_handler("slow", _slow_handler)
    record = await tq.submit("slow", {"duration": 10.0})

    await tq.start()
    await _wait_for(tq, record.id, TaskStatus.FAILED)
    await tq.stop()

    task = await tq.get_task(record.id)
    assert task is not None
    assert task.status == TaskStatus.FAILED
    assert "timed out" in task.error


# ---------------------------------------------------------------------------
# Tests — Dead task recovery on restart
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dead_task_recovery():
    """Tasks stuck in RUNNING on startup should be reset to PENDING."""
    tq = await _make_queue()

    # Manually insert a "stuck" running task
    await storage.db.execute(
        """INSERT INTO tasks (id, task_type, status, params, created_at, progress)
           VALUES (?, ?, ?, ?, ?, ?)""",
        ("stuck-task-1", "test", "running", "{}", "2024-01-01T00:00:00Z", 0.5),
    )
    await storage.db.commit()

    # Only the worker's start() recovers it: initialize() alone is what an api process runs
    tq2 = TaskQueue()
    await tq2.initialize(storage.db)
    task = await tq2.get_task("stuck-task-1", any_tenant=True)
    assert task is not None
    assert task.status == TaskStatus.RUNNING

    ran: list[str] = []

    async def recording_handler(task_id, params, update_progress):
        ran.append(task_id)
        return {}

    tq2.register_handler("test", recording_handler)
    await tq2.start()
    await _wait_for(tq2, "stuck-task-1", TaskStatus.COMPLETED, any_tenant=True)
    await tq2.stop()

    task = await tq2.get_task("stuck-task-1", any_tenant=True)
    assert task is not None
    assert task.status == TaskStatus.COMPLETED
    assert "stuck-task-1" in ran


@pytest.mark.asyncio
async def test_dead_task_recovery_does_not_touch_completed():
    """Completed tasks should not be affected by recovery."""
    tq = await _make_queue()

    await storage.db.execute(
        """INSERT INTO tasks (id, task_type, status, params, result, created_at, completed_at, progress)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        ("done-task", "test", "completed", "{}", '{"ok": true}', "2024-01-01T00:00:00Z", "2024-01-01T00:01:00Z", 1.0),
    )
    await storage.db.commit()

    tq2 = TaskQueue()
    await tq2.initialize(storage.db)

    task = await tq2.get_task("done-task", any_tenant=True)
    assert task is not None
    assert task.status == TaskStatus.COMPLETED


# ---------------------------------------------------------------------------
# Tests — Split roles: an api process and a worker process share the tasks table
# ---------------------------------------------------------------------------


async def _api_queue() -> TaskQueue:
    """The queue of an api-only process (AGENTTEL_ROLE=api): main.py initializes it and never starts it."""
    return await _make_queue()


@pytest.mark.asyncio
async def test_an_api_process_starting_leaves_the_workers_run_alone():
    runs: list[str] = []
    release = asyncio.Event()

    async def handler(task_id, params, update_progress):
        runs.append(task_id)
        await release.wait()
        return {"ok": True}

    worker = await _make_queue()
    worker.register_handler("split_probe", handler)
    await worker.start()
    try:
        record = await worker.submit("split_probe")
        await _wait_for(worker, record.id, TaskStatus.RUNNING, any_tenant=True)

        await _api_queue()
        status_after_api_start = (await worker.get_task(record.id, any_tenant=True)).status
        await asyncio.sleep(0.5)  # a few of the worker's polls
        release.set()
        await _wait_for(worker, record.id, TaskStatus.COMPLETED, any_tenant=True)
        await asyncio.sleep(0.3)
    finally:
        release.set()
        await worker.stop()

    assert status_after_api_start == TaskStatus.RUNNING
    assert runs == [record.id]


@pytest.mark.asyncio
async def test_a_cancel_from_the_api_process_stops_the_workers_run():
    started = asyncio.Event()
    stopped: list[str] = []
    release = asyncio.Event()

    async def handler(task_id, params, update_progress):
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            stopped.append(task_id)
            raise
        return {"ok": True}

    worker = await _make_queue()
    worker.register_handler("split_cancel_probe", handler)
    await worker.start()
    try:
        record = await worker.submit("split_cancel_probe")
        await asyncio.wait_for(started.wait(), timeout=10)

        api = await _api_queue()
        assert await api.cancel_task(record.id) is True
        for _ in range(100):  # the worker sees it within a poll or two
            if stopped:
                break
            await asyncio.sleep(0.05)
        release.set()  # a run the worker didn't stop would finish now and write its result
        await asyncio.sleep(0.3)
    finally:
        release.set()
        await worker.stop()

    row = await worker.get_task(record.id, any_tenant=True)
    assert row.status == TaskStatus.CANCELLED
    assert row.result is None
    assert stopped == [record.id]


@pytest.mark.asyncio
async def test_a_task_waiting_for_a_slot_runs_once():
    runs: list[str] = []
    release = asyncio.Event()

    async def handler(task_id, params, update_progress):
        runs.append(task_id)
        await release.wait()
        return {}

    worker = await _make_queue(max_workers=2)
    worker.register_handler("slot_probe", handler)
    records = [await worker.submit("slot_probe") for _ in range(3)]
    await worker.start()
    try:
        await asyncio.sleep(0.6)  # the third waits for a slot over several polls
        release.set()
        for r in records:
            await _wait_for(worker, r.id, TaskStatus.COMPLETED, any_tenant=True)
        await asyncio.sleep(0.3)
    finally:
        release.set()
        await worker.stop()

    assert sorted(runs) == sorted(r.id for r in records)


@pytest.mark.asyncio
async def test_stopping_the_worker_hands_its_runs_back_as_pending():
    started = asyncio.Event()

    async def handler(task_id, params, update_progress):
        started.set()
        await update_progress(0.5)
        await asyncio.sleep(60)
        return {}

    worker = await _make_queue()
    worker.register_handler("stop_probe", handler)
    await worker.start()
    record = await worker.submit("stop_probe")
    await asyncio.wait_for(started.wait(), timeout=10)
    await _wait_for(worker, record.id, TaskStatus.RUNNING, any_tenant=True)
    await worker.stop()

    row = await worker.get_task(record.id, any_tenant=True)
    assert row.status == TaskStatus.PENDING
    assert row.progress == 0.0


@pytest.mark.asyncio
async def test_a_stop_before_the_handler_starts_hands_the_run_back(monkeypatch):
    announcing = asyncio.Event()
    publish = task_queue_module.event_bus.publish

    async def slow_running_event(kind, event):
        if event.get("status") == TaskStatus.RUNNING.value:
            announcing.set()
            await asyncio.sleep(60)  # the stop lands here, after the claim and before the handler
        await publish(kind, event)

    async def handler(task_id, params, update_progress):
        return {}

    monkeypatch.setattr(task_queue_module.event_bus, "publish", slow_running_event)
    worker = await _make_queue()
    worker.register_handler("claim_window_probe", handler)
    record = await worker.submit("claim_window_probe")
    await worker.start()
    await asyncio.wait_for(announcing.wait(), timeout=10)
    await worker.stop()

    row = await worker.get_task(record.id, any_tenant=True)
    assert row.status == TaskStatus.PENDING


@pytest.mark.asyncio
async def test_a_poll_under_way_when_the_worker_stops_starts_no_run():
    runs: list[str] = []

    async def quick_to_stop(task_id, params, update_progress):
        runs.append(task_id)
        await asyncio.sleep(60)
        return {}

    async def slow_to_stop(task_id, params, update_progress):
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            await asyncio.sleep(1.0)  # cleans up for a while, so stop() is still waiting on it
            raise
        return {}

    worker = await _make_queue(max_workers=2)
    worker.register_handler("quick_stop_probe", quick_to_stop)
    worker.register_handler("slow_stop_probe", slow_to_stop)
    quick = await worker.submit("quick_stop_probe")
    slow = await worker.submit("slow_stop_probe")
    await worker.start()
    await _wait_for(worker, quick.id, TaskStatus.RUNNING, any_tenant=True)
    await _wait_for(worker, slow.id, TaskStatus.RUNNING, any_tenant=True)

    # The worker's next poll goes on only once the quick run is handed back as pending
    poll = worker._stop_cancelled_runs
    polling = asyncio.Event()

    async def poll_after_the_hand_back():
        polling.set()
        while (await worker.get_task(quick.id, any_tenant=True)).status != TaskStatus.PENDING:
            await asyncio.sleep(0.02)
        await poll()

    worker._stop_cancelled_runs = poll_after_the_hand_back
    await asyncio.wait_for(polling.wait(), timeout=10)
    await worker.stop()
    await asyncio.sleep(0.3)

    still_running = dict(worker._active_tasks)
    for t in still_running.values():
        t.cancel()
    assert runs == [quick.id]
    assert still_running == {}
    assert (await worker.get_task(quick.id, any_tenant=True)).status == TaskStatus.PENDING


# ---------------------------------------------------------------------------
# Tests — List with filters
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_tasks_no_filter():
    # Tasks table is global (no tenant scoping), so use unique task types
    # to avoid cross-test pollution leaking into the assertion.
    import uuid
    suffix = uuid.uuid4().hex
    type_a = f"a-{suffix}"
    type_b = f"b-{suffix}"
    tq = await _make_queue()
    tq.register_handler(type_a, _simple_handler)
    tq.register_handler(type_b, _simple_handler)

    await tq.submit(type_a)
    await tq.submit(type_b)
    await tq.submit(type_a)

    a_tasks = await tq.list_tasks(task_type=type_a)
    b_tasks = await tq.list_tasks(task_type=type_b)
    assert len(a_tasks) == 2
    assert len(b_tasks) == 1


@pytest.mark.asyncio
async def test_list_tasks_filter_by_status():
    # Tasks table is global, so combine status filter with a unique task
    # type to isolate this test's rows from other tests' rows.
    import uuid
    type_name = f"status-{uuid.uuid4().hex}"
    tq = await _make_queue()
    tq.register_handler(type_name, _simple_handler)

    r1 = await tq.submit(type_name)
    await tq.submit(type_name)

    # Cancel one
    await tq.cancel_task(r1.id)

    pending = await tq.list_tasks(status="pending", task_type=type_name)
    cancelled = await tq.list_tasks(status="cancelled", task_type=type_name)

    assert len(pending) == 1
    assert len(cancelled) == 1


@pytest.mark.asyncio
async def test_list_tasks_filter_by_type():
    tq = await _make_queue()
    tq.register_handler("alpha", _simple_handler)
    tq.register_handler("beta", _simple_handler)

    await tq.submit("alpha")
    await tq.submit("alpha")
    await tq.submit("beta")

    alpha_tasks = await tq.list_tasks(task_type="alpha")
    beta_tasks = await tq.list_tasks(task_type="beta")

    assert len(alpha_tasks) == 2
    assert len(beta_tasks) == 1


@pytest.mark.asyncio
async def test_list_tasks_with_limit():
    tq = await _make_queue()
    tq.register_handler("test", _simple_handler)

    for _ in range(10):
        await tq.submit("test")

    tasks = await tq.list_tasks(limit=3)
    assert len(tasks) == 3


@pytest.mark.asyncio
async def test_list_tasks_combined_filters():
    tq = await _make_queue()
    tq.register_handler("x", _simple_handler)
    tq.register_handler("y", _simple_handler)

    r1 = await tq.submit("x")
    await tq.submit("x")
    await tq.submit("y")

    await tq.cancel_task(r1.id)

    result = await tq.list_tasks(status="cancelled", task_type="x")
    assert len(result) == 1
    assert result[0].id == r1.id


# ---------------------------------------------------------------------------
# Tests — API endpoints
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_api_submit_task(client):
    # Initialize task queue for this test
    tq = await _make_queue()
    tq.register_handler("test", _simple_handler)

    # Monkey-patch the singleton so the API uses our test queue
    import agenttel_server.core.task_queue as tq_module
    original = tq_module.task_queue
    tq_module.task_queue = tq

    # Also patch the import in the API module
    import agenttel_server.api.tasks as api_module
    api_module.task_queue = tq

    try:
        resp = await client.post("/api/tasks", json={"task_type": "test", "params": {"k": "v"}})
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["task_type"] == "test"
        assert data["status"] == "pending"
        assert data["params"] == {"k": "v"}
    finally:
        tq_module.task_queue = original
        api_module.task_queue = original


@pytest.mark.asyncio
async def test_api_list_tasks(client):
    # Tasks table is global, so use a per-test task_type and filter.
    import uuid
    type_name = f"test-{uuid.uuid4().hex}"
    tq = await _make_queue()
    tq.register_handler(type_name, _simple_handler)

    import agenttel_server.api.tasks as api_module
    import agenttel_server.core.task_queue as tq_module
    original = tq_module.task_queue
    tq_module.task_queue = tq
    api_module.task_queue = tq

    try:
        await tq.submit(type_name, {"a": 1})
        await tq.submit(type_name, {"a": 2})

        resp = await client.get(f"/api/tasks?task_type={type_name}")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert len(data) == 2
    finally:
        tq_module.task_queue = original
        api_module.task_queue = original


@pytest.mark.asyncio
async def test_api_get_task(client):
    tq = await _make_queue()
    tq.register_handler("test", _simple_handler)

    import agenttel_server.api.tasks as api_module
    import agenttel_server.core.task_queue as tq_module
    original = tq_module.task_queue
    tq_module.task_queue = tq
    api_module.task_queue = tq

    try:
        record = await tq.submit("test")
        resp = await client.get(f"/api/tasks/{record.id}")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["id"] == record.id
    finally:
        tq_module.task_queue = original
        api_module.task_queue = original


@pytest.mark.asyncio
async def test_api_get_task_not_found(client):
    tq = await _make_queue()

    import agenttel_server.api.tasks as api_module
    import agenttel_server.core.task_queue as tq_module
    original = tq_module.task_queue
    tq_module.task_queue = tq
    api_module.task_queue = tq

    try:
        resp = await client.get("/api/tasks/nonexistent")
        assert resp.status_code == 404
    finally:
        tq_module.task_queue = original
        api_module.task_queue = original


@pytest.mark.asyncio
async def test_api_cancel_task(client):
    tq = await _make_queue()
    tq.register_handler("test", _simple_handler)

    import agenttel_server.api.tasks as api_module
    import agenttel_server.core.task_queue as tq_module
    original = tq_module.task_queue
    tq_module.task_queue = tq
    api_module.task_queue = tq

    try:
        record = await tq.submit("test")
        resp = await client.delete(f"/api/tasks/{record.id}")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["cancelled"] == record.id

        # Verify it's cancelled
        task = await tq.get_task(record.id)
        assert task.status == TaskStatus.CANCELLED
    finally:
        tq_module.task_queue = original
        api_module.task_queue = original


@pytest.mark.asyncio
async def test_api_cancel_nonexistent_task(client):
    tq = await _make_queue()

    import agenttel_server.api.tasks as api_module
    import agenttel_server.core.task_queue as tq_module
    original = tq_module.task_queue
    tq_module.task_queue = tq
    api_module.task_queue = tq

    try:
        resp = await client.delete("/api/tasks/does-not-exist")
        assert resp.status_code == 404
    finally:
        tq_module.task_queue = original
        api_module.task_queue = original


@pytest.mark.asyncio
async def test_api_list_tasks_with_filters(client):
    # Tasks table is global, so use per-test task types. The "status=pending"
    # filter alone would match other tests' tasks, so the second assertion
    # checks the per-test types' pending count via task_type filtering.
    import uuid
    suffix = uuid.uuid4().hex
    type_alpha = f"alpha-{suffix}"
    type_beta = f"beta-{suffix}"
    tq = await _make_queue()
    tq.register_handler(type_alpha, _simple_handler)
    tq.register_handler(type_beta, _simple_handler)

    import agenttel_server.api.tasks as api_module
    import agenttel_server.core.task_queue as tq_module
    original = tq_module.task_queue
    tq_module.task_queue = tq
    api_module.task_queue = tq

    try:
        await tq.submit(type_alpha)
        await tq.submit(type_beta)

        resp = await client.get(f"/api/tasks?task_type={type_alpha}")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert len(data) == 1
        assert data[0]["task_type"] == type_alpha

        # Verify both per-test tasks are pending by checking each type
        resp_a = await client.get(f"/api/tasks?status=pending&task_type={type_alpha}")
        resp_b = await client.get(f"/api/tasks?status=pending&task_type={type_beta}")
        assert resp_a.status_code == 200
        assert resp_b.status_code == 200
        assert len(resp_a.json()["data"]) == 1
        assert len(resp_b.json()["data"]) == 1
    finally:
        tq_module.task_queue = original
        api_module.task_queue = original


# ---------------------------------------------------------------------------
# Tests — Built-in handlers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_builtin_metrics_rollup_handler_is_a_no_op():
    """Rollups moved into the telemetry store; tasks queued before the upgrade
    finish with a clear 'skipped' instead of failing."""
    from agenttel_server.core.task_handlers import metrics_rollup_handler

    progress_values = []

    async def track_progress(p):
        progress_values.append(p)

    result = await metrics_rollup_handler("t1", {}, track_progress)

    assert result == {"skipped": "rollups are computed by the telemetry store"}
    assert progress_values[-1] == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_builtin_report_generation_handler():
    from agenttel_server.core.task_handlers import report_generation_handler

    progress_values = []

    async def track_progress(p):
        progress_values.append(p)

    result = await report_generation_handler("t2", {"report_type": "detailed"}, track_progress)
    assert result["report_type"] == "detailed"
    assert "generated_at" in result
    assert "sections" in result
    assert len(progress_values) == 3


@pytest.mark.asyncio
async def test_builtin_cleanup_handler():
    from agenttel_server.core.task_handlers import cleanup_handler

    progress_values = []

    async def track_progress(p):
        progress_values.append(p)

    result = await cleanup_handler("t3", {"retention_days": 7}, track_progress)
    assert result["retention_days"] == 7
    assert result["cleaned"] is True


@pytest.mark.asyncio
async def test_register_builtin_handlers():
    from agenttel_server.core.task_handlers import register_builtin_handlers

    tq = await _make_queue()
    register_builtin_handlers(tq)

    assert "metrics_rollup" in tq._handlers
    assert "report_generation" in tq._handlers
    assert "cleanup" in tq._handlers


# ---------------------------------------------------------------------------
# Tests — Multiple tasks processed in sequence
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_multiple_tasks_all_complete():
    tq = await _make_queue()
    tq.register_handler("test", _simple_handler)

    records = []
    for i in range(5):
        r = await tq.submit("test", {"i": i})
        records.append(r)

    await tq.start()
    for _ in range(200):  # up to 10 s
        await asyncio.sleep(0.05)
        all_done = True
        for r in records:
            t = await tq.get_task(r.id)
            if t.status != TaskStatus.COMPLETED:
                all_done = False
                break
        if all_done:
            break
    await tq.stop()

    for r in records:
        task = await tq.get_task(r.id)
        assert task.status == TaskStatus.COMPLETED


# ---------------------------------------------------------------------------
# Tests — Edge cases
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_start_and_stop_without_tasks():
    """Starting and stopping with no tasks should not raise."""
    tq = await _make_queue()
    await tq.start()
    await asyncio.sleep(0.1)
    await tq.stop()


@pytest.mark.asyncio
async def test_task_record_model_serialization():
    """TaskRecord should serialize/deserialize correctly."""
    record = TaskRecord(
        id="test-id",
        task_type="demo",
        status=TaskStatus.COMPLETED,
        params={"key": "value"},
        result={"output": 42},
        error=None,
        created_at="2024-01-01T00:00:00Z",
        started_at="2024-01-01T00:00:01Z",
        completed_at="2024-01-01T00:00:02Z",
        progress=1.0,
    )
    d = record.model_dump()
    assert d["status"] == "completed"
    assert d["result"]["output"] == 42

    restored = TaskRecord(**d)
    assert restored.id == record.id
    assert restored.status == TaskStatus.COMPLETED


@pytest.mark.asyncio
async def test_progress_clamping():
    """Progress values outside 0-1 should be clamped."""
    clamped_values = []

    async def clamp_handler(task_id, params, update_progress):
        await update_progress(-0.5)
        await update_progress(1.5)
        return {}

    tq = await _make_queue()
    tq.register_handler("clamp", clamp_handler)
    record = await tq.submit("clamp")

    await tq.start()
    await _wait_for(tq, record.id, TaskStatus.COMPLETED)
    await tq.stop()

    # The task should complete successfully despite out-of-range progress values
    task = await tq.get_task(record.id)
    assert task.status == TaskStatus.COMPLETED


# ---------------------------------------------------------------------------
# Tests — Tenants (tasks were readable and cancellable by every tenant)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tasks_belong_to_the_tenant_that_submitted_them(isolated_test_tenant):
    import uuid

    from agenttel_server.platform.context import set_tenant_id

    tq = await _make_queue()
    other = f"test_{uuid.uuid4().hex}"
    set_tenant_id(other)
    theirs = await tq.submit("test", {"secret": "theirs"})
    set_tenant_id(isolated_test_tenant)
    mine = await tq.submit("test", {"secret": "mine"})

    assert [t.id for t in await tq.list_tasks()] == [mine.id]
    assert await tq.get_task(theirs.id) is None
    assert await tq.cancel_task(theirs.id) is False
    assert (await tq.get_task(theirs.id, any_tenant=True)).status == TaskStatus.PENDING


@pytest.mark.asyncio
async def test_a_task_runs_as_the_tenant_that_submitted_it(isolated_test_tenant):
    import uuid

    from agenttel_server.platform.context import get_tenant_id, set_tenant_id

    async def whoami(task_id, params, update_progress):
        return {"tenant": get_tenant_id()}

    tq = await _make_queue()
    tq.register_handler("whoami", whoami)
    submitter = f"test_{uuid.uuid4().hex}"
    set_tenant_id(submitter)
    record = await tq.submit("whoami")
    set_tenant_id(isolated_test_tenant)  # the worker starts from another tenant's context

    await tq.start()
    await _wait_for(tq, record.id, TaskStatus.COMPLETED, any_tenant=True)
    await tq.stop()

    assert (await tq.get_task(record.id, any_tenant=True)).result == {"tenant": submitter}
