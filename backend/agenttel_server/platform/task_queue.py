"""In-process async task queue backed by PostgreSQL for persistence.

Provides a general-purpose background task execution system with:
- PostgreSQL persistence (tasks survive restarts)
- Configurable concurrency via asyncio.Semaphore
- Progress reporting via callback
- Task timeout support
- Dead task recovery on startup
- WebSocket event integration for real-time progress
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
        # Recover tasks that were running when the process stopped
        await self._recover_dead_tasks()
        logger.info("TaskQueue initialized (max_workers=%d)", self._max_workers)

    async def _recover_dead_tasks(self) -> None:
        """Reset tasks stuck in RUNNING status back to PENDING."""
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

        now = _utcnow()

        # If running, cancel the asyncio task
        if task_id in self._active_tasks:
            self._active_tasks[task_id].cancel()

        await self._db.execute(
            "UPDATE tasks SET status = ?, completed_at = ? WHERE id = ?",
            (TaskStatus.CANCELLED.value, now, task_id),
        )
        await self._db.commit()

        await event_bus.publish(
            "task_progress",
            {"task_id": task_id, "status": TaskStatus.CANCELLED.value, "progress": task.progress},
        )

        logger.info("Task cancelled: %s", task_id)
        return True

    async def start(self) -> None:
        """Start the background worker."""
        self._running = True
        self._worker_task = asyncio.create_task(self._worker())
        logger.info("TaskQueue worker started")

    async def stop(self) -> None:
        """Stop the worker gracefully, waiting for current tasks."""
        self._running = False

        # Cancel all active task executions
        for _task_id, t in list(self._active_tasks.items()):
            t.cancel()

        # Wait briefly for active tasks to wrap up
        if self._active_tasks:
            await asyncio.gather(*self._active_tasks.values(), return_exceptions=True)

        if self._worker_task is not None:
            self._worker_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._worker_task
            self._worker_task = None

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
        async with self._db.execute(
            "SELECT * FROM tasks WHERE status = ? ORDER BY created_at ASC",
            (TaskStatus.PENDING.value,),
        ) as cur:
            rows = await cur.fetchall()

        for row in rows:
            record = self._row_to_record(row)
            handler = self._handlers.get(record.task_type)
            if handler is None:
                logger.warning("No handler for task type: %s", record.task_type)
                await self._db.execute(
                    "UPDATE tasks SET status = ?, error = ?, completed_at = ? WHERE id = ?",
                    (
                        TaskStatus.FAILED.value,
                        f"No handler registered for task type: {record.task_type}",
                        _utcnow(),
                        record.id,
                    ),
                )
                await self._db.commit()
                continue

            # Launch execution under semaphore control
            task = asyncio.create_task(self._execute_task(record, handler))
            self._active_tasks[record.id] = task
            # Don't await — let multiple tasks run concurrently

    async def _execute_task(self, record: TaskRecord, handler: TaskHandler) -> None:
        """Execute a single task with timeout, progress tracking, and error handling."""
        if self._db is None:
            raise RuntimeError("Storage not initialized -- call initialize() first")
        task_id = record.id

        # The handler acts for the tenant that submitted the task (this coroutine
        # runs in its own asyncio Task, so the context var is local to it).
        set_tenant_id(record.tenant_id)

        async with self._semaphore:  # type: ignore[union-attr]
            # Re-check status — might have been cancelled between pickup and semaphore acquire
            current = await self.get_task(task_id, any_tenant=True)
            if current is None or current.status != TaskStatus.PENDING:
                self._active_tasks.pop(task_id, None)
                return

            now = _utcnow()
            await self._db.execute(
                "UPDATE tasks SET status = ?, started_at = ? WHERE id = ?",
                (TaskStatus.RUNNING.value, now, task_id),
            )
            await self._db.commit()

            await event_bus.publish(
                "task_progress",
                {"task_id": task_id, "status": TaskStatus.RUNNING.value, "progress": 0.0},
            )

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

            try:
                result = await asyncio.wait_for(
                    handler(task_id, record.params, update_progress),
                    timeout=self._default_timeout,
                )
                completed_at = _utcnow()
                await self._db.execute(
                    "UPDATE tasks SET status = ?, result = ?, completed_at = ?, progress = 1.0 WHERE id = ?",
                    (TaskStatus.COMPLETED.value, json.dumps(result), completed_at, task_id),
                )
                await self._db.commit()

                await event_bus.publish(
                    "task_progress",
                    {"task_id": task_id, "status": TaskStatus.COMPLETED.value, "progress": 1.0},
                )
                logger.info("Task completed: %s", task_id)

            except asyncio.TimeoutError:
                error_msg = f"Task timed out after {self._default_timeout}s"
                completed_at = _utcnow()
                await self._db.execute(
                    "UPDATE tasks SET status = ?, error = ?, completed_at = ? WHERE id = ?",
                    (TaskStatus.FAILED.value, error_msg, completed_at, task_id),
                )
                await self._db.commit()

                await event_bus.publish(
                    "task_progress",
                    {"task_id": task_id, "status": TaskStatus.FAILED.value, "progress": 0.0, "error": error_msg},
                )
                logger.warning("Task timed out: %s", task_id)

            except asyncio.CancelledError:
                # Task was cancelled externally (e.g. via cancel_task or shutdown)
                logger.info("Task execution cancelled: %s", task_id)

            except Exception as exc:
                error_msg = str(exc)
                completed_at = _utcnow()
                await self._db.execute(
                    "UPDATE tasks SET status = ?, error = ?, completed_at = ? WHERE id = ?",
                    (TaskStatus.FAILED.value, error_msg, completed_at, task_id),
                )
                await self._db.commit()

                await event_bus.publish(
                    "task_progress",
                    {"task_id": task_id, "status": TaskStatus.FAILED.value, "progress": 0.0, "error": error_msg},
                )
                logger.exception("Task failed: %s", task_id)

            finally:
                self._active_tasks.pop(task_id, None)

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
