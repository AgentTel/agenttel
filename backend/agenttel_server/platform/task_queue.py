"""In-process async task queue backed by PostgreSQL for persistence.

Provides a general-purpose background task execution system with:
- PostgreSQL persistence (tasks survive restarts)
- Configurable concurrency via asyncio.Semaphore
- Progress reporting via callback
- Task timeout support
- Dead task recovery when the worker starts
- WebSocket event integration for real-time progress

With split roles (``platform/roles.py``) an api process and a worker process share the tasks
table, and only the worker runs tasks. So each change of a row's status is conditional on the
status it expects: the worker claims a pending row, records how a run ended only while the row
is still running, and stops a run whose row an api process has cancelled.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Callable, Coroutine
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel
from ulid import ULID

from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.ws.events import event_bus

logger = logging.getLogger(__name__)

class TaskStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class TaskRecord(BaseModel):
    id: str
    tenant_id: str = "default"  # the tenant that submitted it; the task runs as that tenant
    task_type: str
    status: TaskStatus
    params: dict = {}
    result: dict | None = None
    error: str | None = None
    created_at: str
    started_at: str | None = None
    completed_at: str | None = None
    progress: float = 0.0


# Type alias for handler functions.
# Handler signature: async def handler(task_id, params, update_progress) -> dict
TaskHandler = Callable[
    [str, dict, Callable[[float], Coroutine[Any, Any, None]]],
    Coroutine[Any, Any, dict],
]


def _utcnow() -> str:
    """Return current UTC time as ISO-format string."""
    return datetime.now(timezone.utc).isoformat()


class TaskQueue:
    """In-process async task queue backed by PostgreSQL for persistence."""

    def __init__(self, max_workers: int = 3, default_timeout: float = 300.0) -> None:
        self._handlers: dict[str, TaskHandler] = {}
        self._max_workers = max_workers
        self._default_timeout = default_timeout
        self._db: Any = None
        self._semaphore: asyncio.Semaphore | None = None
        self._worker_task: asyncio.Task | None = None
        self._running = False
        self._active_tasks: dict[str, asyncio.Task] = {}

    async def initialize(self, db: Any) -> None:
        """Initialize the task queue with the database connection.

        The tasks table is already created by the PostgreSQL schema.
        """
        self._db = db
        self._semaphore = asyncio.Semaphore(self._max_workers)
        logger.info("TaskQueue initialized (max_workers=%d)", self._max_workers)

    async def _recover_dead_tasks(self) -> None:
        """Reset tasks stuck in RUNNING status back to PENDING.

        Only ``start()`` calls this, in the process that runs tasks: an api process also
        initializes the queue, and resetting rows there would requeue the worker's live runs.
        """
        if self._db is None:
            raise RuntimeError("Storage not initialized -- call initialize() first")
        async with self._db.execute(
            "SELECT id FROM tasks WHERE status = ?", (TaskStatus.RUNNING.value,)
        ) as cur:
            rows = await cur.fetchall()
        if rows:
            await self._db.execute(
                "UPDATE tasks SET status = ?, progress = 0.0 WHERE status = ?",
                (TaskStatus.PENDING.value, TaskStatus.RUNNING.value),
            )
            await self._db.commit()
            count = len(rows)
            logger.info("Recovered %d dead tasks back to pending", count)

    def register_handler(self, task_type: str, handler: TaskHandler) -> None:
        """Register an async handler function for a task type."""
        self._handlers[task_type] = handler
        logger.info("Registered task handler: %s", task_type)

    async def submit(self, task_type: str, params: dict | None = None) -> TaskRecord:
        """Submit a new task. Returns immediately with a TaskRecord."""
        if self._db is None:
            raise RuntimeError("Storage not initialized -- call initialize() first")
        if params is None:
            params = {}

        task_id = str(ULID())
        now = _utcnow()

        record = TaskRecord(
            id=task_id,
            tenant_id=get_tenant_id(),
            task_type=task_type,
            status=TaskStatus.PENDING,
            params=params,
            created_at=now,
        )

        await self._db.execute(
            """INSERT INTO tasks (id, tenant_id, task_type, status, params, created_at, progress)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                record.id,
                record.tenant_id,
                record.task_type,
                record.status.value,
                json.dumps(record.params),
                record.created_at,
                record.progress,
            ),
        )
        await self._db.commit()
        logger.info("Task submitted: %s (type=%s)", task_id, task_type)
        return record

    async def get_task(self, task_id: str, *, any_tenant: bool = False) -> TaskRecord | None:
        """Fetch one of the current tenant's tasks by ID (only the worker reads any tenant's)."""
        if self._db is None:
            raise RuntimeError("Storage not initialized -- call initialize() first")
        sql, args = "SELECT * FROM tasks WHERE id = ? AND tenant_id = ?", [task_id, get_tenant_id()]
        if any_tenant:
            sql, args = "SELECT * FROM tasks WHERE id = ?", [task_id]
        async with self._db.execute(sql, args) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        return self._row_to_record(row)

    async def list_tasks(
        self,
        status: str | None = None,
        task_type: str | None = None,
        limit: int = 50,
    ) -> list[TaskRecord]:
        """The current tenant's tasks, newest first, with optional filters."""
        if self._db is None:
            raise RuntimeError("Storage not initialized -- call initialize() first")
        conditions: list[str] = ["tenant_id = ?"]
        params: list[Any] = [get_tenant_id()]

        if status is not None:
            conditions.append("status = ?")
            params.append(status)
        if task_type is not None:
            conditions.append("task_type = ?")
            params.append(task_type)

        where = ""
        if conditions:
            where = "WHERE " + " AND ".join(conditions)

        sql = f"SELECT * FROM tasks {where} ORDER BY created_at DESC LIMIT ?"
        params.append(limit)

        async with self._db.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return [self._row_to_record(r) for r in rows]

    async def cancel_task(self, task_id: str) -> bool:
        """Cancel one of the current tenant's pending or running tasks. Returns True if cancelled."""
        if self._db is None:
            raise RuntimeError("Storage not initialized -- call initialize() first")
        task = await self.get_task(task_id)
        if task is None:
            return False

        if task.status not in (TaskStatus.PENDING, TaskStatus.RUNNING):
            return False

        cur = await self._db.execute(
            "UPDATE tasks SET status = ?, completed_at = ? WHERE id = ? AND tenant_id = ? AND status IN (?, ?)",
            (
                TaskStatus.CANCELLED.value,
                _utcnow(),
                task_id,
                task.tenant_id,
                TaskStatus.PENDING.value,
                TaskStatus.RUNNING.value,
            ),
        )
        await self._db.commit()
        if cur.rowcount != 1:  # it finished in the meantime
            return False

        # A run in this process stops now; a worker process's stops at its next poll.
        if task_id in self._active_tasks:
            self._active_tasks[task_id].cancel()

        await event_bus.publish(
            "task_progress",
            {"task_id": task_id, "status": TaskStatus.CANCELLED.value, "progress": task.progress},
        )

        logger.info("Task cancelled: %s", task_id)
        return True

    async def start(self) -> None:
        """Start the background worker, first requeueing runs a stopped worker left behind."""
        await self._recover_dead_tasks()
        self._running = True
        self._worker_task = asyncio.create_task(self._worker())
        logger.info("TaskQueue worker started")

    async def stop(self) -> None:
        """Stop the worker, handing the runs it cancels back as pending for the next start."""
        self._running = False

        # Stop polling first: a poll still under way would start again a run handed back below
        if self._worker_task is not None:
            self._worker_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._worker_task
            self._worker_task = None

        # Cancel all active task executions
        for _task_id, t in list(self._active_tasks.items()):
            t.cancel()

        # Wait briefly for active tasks to wrap up
        if self._active_tasks:
            await asyncio.gather(*self._active_tasks.values(), return_exceptions=True)

        logger.info("TaskQueue worker stopped")

    async def _worker(self) -> None:
        """Background worker that polls for pending tasks and dispatches them."""
        while self._running:
            try:
                await self._process_pending()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.exception("TaskQueue worker error: %s", e)
            await asyncio.sleep(0.1)

    async def _process_pending(self) -> None:
        """Pick up pending tasks and execute them with concurrency control."""
        if self._db is None:
            raise RuntimeError("Storage not initialized -- call initialize() first")
        await self._stop_cancelled_runs()
        async with self._db.execute(
            "SELECT * FROM tasks WHERE status = ? ORDER BY created_at ASC",
            (TaskStatus.PENDING.value,),
        ) as cur:
            rows = await cur.fetchall()

        for row in rows:
            record = self._row_to_record(row)
            if record.id in self._active_tasks:  # started already, waiting for a slot
                continue
            handler = self._handlers.get(record.task_type)
            if handler is None:
                logger.warning("No handler for task type: %s", record.task_type)
                await self._db.execute(
                    "UPDATE tasks SET status = ?, error = ?, completed_at = ? WHERE id = ? AND status = ?",
                    (
                        TaskStatus.FAILED.value,
                        f"No handler registered for task type: {record.task_type}",
                        _utcnow(),
                        record.id,
                        TaskStatus.PENDING.value,
                    ),
                )
                await self._db.commit()
                continue

            # Launch execution under semaphore control
            task = asyncio.create_task(self._execute_task(record, handler))
            self._active_tasks[record.id] = task
            # Leaves the map however it ends, cancelled while waiting for a slot too
            task.add_done_callback(lambda _t, task_id=record.id: self._active_tasks.pop(task_id, None))
            # Don't await — let multiple tasks run concurrently

    async def _stop_cancelled_runs(self) -> None:
        """Stop this worker's runs whose rows were cancelled, by an api process among others."""
        if not self._active_tasks:
            return
        ids = list(self._active_tasks)
        marks = ", ".join("?" for _ in ids)
        async with self._db.execute(
            f"SELECT id FROM tasks WHERE status = ? AND id IN ({marks})",
            (TaskStatus.CANCELLED.value, *ids),
        ) as cur:
            rows = await cur.fetchall()
        for row in rows:
            task = self._active_tasks.get(row["id"])
            if task is not None:
                task.cancel()

    async def _finish(
        self, task_id: str, status: TaskStatus, *, result: dict | None = None, error: str | None = None
    ) -> None:
        """Record how a run ended, unless its row left RUNNING meanwhile (a cancel wins)."""
        if self._db is None:
            raise RuntimeError("Storage not initialized -- call initialize() first")
        completed = status == TaskStatus.COMPLETED
        cur = await self._db.execute(
            "UPDATE tasks SET status = ?, result = ?, error = ?, completed_at = ?"
            + (", progress = 1.0" if completed else "")
            + " WHERE id = ? AND status = ?",
            (
                status.value,
                json.dumps(result) if completed else None,
                error,
                _utcnow(),
                task_id,
                TaskStatus.RUNNING.value,
            ),
        )
        await self._db.commit()
        if cur.rowcount != 1:
            logger.info("Task %s was no longer running, so it isn't marked %s", task_id, status.value)
            return
        event: dict[str, Any] = {"task_id": task_id, "status": status.value, "progress": 1.0 if completed else 0.0}
        if error is not None:
            event["error"] = error
        await event_bus.publish("task_progress", event)

    async def _execute_task(self, record: TaskRecord, handler: TaskHandler) -> None:
        """Execute a single task with timeout, progress tracking, and error handling."""
        if self._db is None:
            raise RuntimeError("Storage not initialized -- call initialize() first")
        task_id = record.id

        # The handler acts for the tenant that submitted the task (this coroutine
        # runs in its own asyncio Task, so the context var is local to it).
        set_tenant_id(record.tenant_id)

        async with self._semaphore:  # type: ignore[union-attr]
            async def update_progress(progress: float) -> None:
                """Callback for handlers to report progress."""
                clamped = max(0.0, min(1.0, progress))
                if self._db is None:
                    raise RuntimeError("Storage not initialized -- call initialize() first")
                await self._db.execute(
                    "UPDATE tasks SET progress = ? WHERE id = ?",
                    (clamped, task_id),
                )
                await self._db.commit()
                await event_bus.publish(
                    "task_progress",
                    {"task_id": task_id, "status": TaskStatus.RUNNING.value, "progress": clamped},
                )

            # The claim is inside the try, so a stop that lands before the handler starts hands it back too
            try:
                # Claim it only if it's still pending: it may have been cancelled while it waited
                claimed = await self._db.execute(
                    "UPDATE tasks SET status = ?, started_at = ? WHERE id = ? AND status = ?",
                    (TaskStatus.RUNNING.value, _utcnow(), task_id, TaskStatus.PENDING.value),
                )
                await self._db.commit()
                if claimed.rowcount != 1:
                    return

                await event_bus.publish(
                    "task_progress",
                    {"task_id": task_id, "status": TaskStatus.RUNNING.value, "progress": 0.0},
                )

                result = await asyncio.wait_for(
                    handler(task_id, record.params, update_progress),
                    timeout=self._default_timeout,
                )
                await self._finish(task_id, TaskStatus.COMPLETED, result=result)
                logger.info("Task completed: %s", task_id)

            except asyncio.TimeoutError:
                await self._finish(
                    task_id, TaskStatus.FAILED, error=f"Task timed out after {self._default_timeout}s"
                )
                logger.warning("Task timed out: %s", task_id)

            except asyncio.CancelledError:
                # Cancelled (cancel_task, in this process or another) or the worker stopping
                logger.info("Task execution cancelled: %s", task_id)
                if not self._running:
                    # Shutdown: hand the run back, so the next start runs it again
                    await self._db.execute(
                        "UPDATE tasks SET status = ?, progress = 0.0 WHERE id = ? AND status = ?",
                        (TaskStatus.PENDING.value, task_id, TaskStatus.RUNNING.value),
                    )
                    await self._db.commit()

            except Exception as exc:
                await self._finish(task_id, TaskStatus.FAILED, error=str(exc))
                logger.exception("Task failed: %s", task_id)

    def _row_to_record(self, r: Any) -> TaskRecord:
        """Convert a database row to a TaskRecord."""
        result_raw = r["result"]
        result = json.loads(result_raw) if result_raw is not None else None
        params_raw = r["params"]
        params = json.loads(params_raw) if params_raw else {}

        return TaskRecord(
            id=r["id"],
            tenant_id=r["tenant_id"],
            task_type=r["task_type"],
            status=TaskStatus(r["status"]),
            params=params,
            result=result,
            error=r["error"],
            created_at=r["created_at"],
            started_at=r["started_at"],
            completed_at=r["completed_at"],
            progress=r["progress"],
        )


# Singleton
task_queue = TaskQueue()
