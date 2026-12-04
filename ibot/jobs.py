"""Background jobs — the thing that makes the bot answer while it works.

A command like ``/unfollowers`` takes minutes. The old bot ran it *inside*
the poll: the poll was blocked until the whole cleanup was over, so a
customer who wrote in the meantime waited minutes for an answer, and the
answer to the command itself only appeared at the very end.

This module fixes that with three pieces:

* a **job** — one unit of work with a status, a progress line and a result;
* a **runner** — a small pool of workers that run jobs side by side, so a
  cleanup and a ``/scan`` can happen at the same time and neither of them
  blocks the inbox;
* **live feedback** — the job posts into the same conversation it was
  started from, every few seconds, so you can watch it work instead of
  staring at nothing.

Nothing here knows about Instagram. The job is a callable; the runner only
knows how to start it, watch it, cancel it and report on it.
"""

from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from . import log

log = log.get(__name__)


@dataclass
class Job:
    """One unit of work running in the background."""

    id: int
    kind: str
    label: str = ""
    thread_id: str = ""
    status: str = "queued"       # queued | running | done | failed | cancelled
    progress: str = ""
    result: str = ""
    error: str = ""
    created_at: float = field(default_factory=time.time)
    started_at: float = 0.0
    finished_at: float = 0.0
    # Extra arguments the body of the job is called with.
    extra: tuple = field(default=(), repr=False)
    _cancel: threading.Event = field(default_factory=threading.Event, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _last_post: float = field(default=0.0, repr=False)

    # ------------------------------------------------------------- control
    def cancel(self) -> None:
        """Ask the job to stop at its next safe point."""
        self._cancel.set()
        with self._lock:
            if self.status == "queued":
                self.status = "cancelled"

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def check_cancelled(self) -> None:
        """Raise if the job was cancelled — call this between steps."""
        if self._cancel.is_set():
            raise JobCancelled(f"job {self.id} was cancelled")

    # ------------------------------------------------------------ progress
    def report(self, text: str, notifier=None, interval: float = 8.0) -> None:
        """Record a progress line and post it if enough time has passed.

        The throttle matters: a cleanup of two hundred accounts would
        otherwise post two hundred messages into the chat. One every few
        seconds is enough to see that it is alive.
        """
        text = str(text or "")
        with self._lock:
            self.progress = text
            now = time.time()
            due = (now - self._last_post) >= max(0.5, float(interval or 0))
            if due:
                self._last_post = now
        if due and notifier is not None and self.thread_id:
            try:
                notifier(self.thread_id, text)
            except Exception as exc:  # noqa: BLE001
                log.warning("could not post the progress of job %s: %s", self.id, exc)

    # -------------------------------------------------------------- status
    @property
    def elapsed_ms(self) -> int:
        if not self.started_at:
            return 0
        end = self.finished_at or time.time()
        return int((end - self.started_at) * 1000)

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "label": self.label,
            "thread_id": self.thread_id,
            "status": self.status,
            "progress": self.progress,
            "result": self.result,
            "error": self.error,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "elapsed_ms": self.elapsed_ms,
        }

    def line(self) -> str:
        """One line for the ``/jobs`` list."""
        mark = {
            "queued": "⏳",
            "running": "⚙️",
            "done": "✅",
            "failed": "❌",
            "cancelled": "🚫",
        }.get(self.status, "•")
        text = self.progress or self.result or self.error or self.label
        return f"{mark} #{self.id} {self.kind} · {text} · {self.elapsed_ms} ms"


class JobCancelled(RuntimeError):
    """Raised inside a job when it was cancelled."""


class JobProgress:
    """What a job body uses to talk to the chat it was started from.

    It is a callable — ``progress("half way")`` posts a line — and it
    knows whether the job has been cancelled, so a long loop can stop
    between two steps instead of in the middle of one.
    """

    def __init__(self, job: "Job", runner=None):
        self.job = job
        self.runner = runner

    def __call__(self, text: str) -> None:
        interval = self.runner.progress_interval if self.runner else 8.0
        notifier = self.runner.notifier if self.runner else None
        self.job.report(text, notifier, interval)

    @property
    def cancelled(self) -> bool:
        return self.job.cancelled

    def check(self) -> None:
        """Stop here if the job was cancelled."""
        self.job.check_cancelled()


class JobRunner:
    """Runs jobs side by side and reports on them.

    The pool is deliberately small. Two or three jobs at a time is enough to
    keep the bot useful while something long is running, and it keeps the
    number of simultaneous requests to Instagram low — which is the whole
    point of the risk guard.
    """

    def __init__(
        self,
        cfg=None,
        store=None,
        notifier: Callable[[str, str], None] | None = None,
        max_parallel: int | None = None,
    ):
        self.cfg = cfg
        self.store = store
        self.notifier = notifier
        self._max_parallel = max_parallel
        self._queue: "queue.Queue[tuple[Job, Callable[[Job], Any]]]" = queue.Queue()
        self._jobs: dict[int, Job] = {}
        self._lock = threading.RLock()
        self._next_id = 1
        self._workers: list[threading.Thread] = []
        self._running = False

    # ------------------------------------------------------------- settings
    def _num(self, path: str, default: float) -> float:
        if self.cfg is None:
            return default
        try:
            return float(self.cfg.get(path, default) or default)
        except (TypeError, ValueError):
            return default

    @property
    def max_parallel(self) -> int:
        if self._max_parallel is not None:
            return max(1, int(self._max_parallel))
        return max(1, int(self._num("jobs.max_parallel", 3) or 3))

    @property
    def progress_interval(self) -> float:
        return max(0.5, float(self._num("jobs.progress_interval_seconds", 8) or 8))

    # --------------------------------------------------------------- life
    def start(self) -> None:
        """Start the workers."""
        if self._running:
            return
        self._running = True
        for i in range(self.max_parallel):
            thread = threading.Thread(target=self._worker, name=f"job-worker-{i}", daemon=True)
            thread.start()
            self._workers.append(thread)
        log.info("the job runner is up (%d workers)", self.max_parallel)

    def stop(self) -> None:
        """Stop the workers and cancel everything that is still queued."""
        self._running = False
        with self._lock:
            for job in self._jobs.values():
                if job.status in ("queued", "running"):
                    job.cancel()
        for _ in self._workers:
            try:
                self._queue.put_nowait((None, None))  # type: ignore[arg-type]
            except Exception:  # noqa: BLE001
                pass

    # -------------------------------------------------------------- submit
    def submit(
        self,
        kind: str,
        fn: Callable[..., Any],
        label: str = "",
        thread_id: str = "",
        extra: tuple | None = None,
    ) -> Job:
        """Queue a job. It starts as soon as a worker is free.

        The body is always called as ``fn(job, *extra)`` — the job
        first, so it can be cancelled, and then whatever it needs.
        """
        with self._lock:
            job = Job(
                id=self._next_id,
                kind=kind,
                label=label or kind,
                thread_id=thread_id,
                extra=tuple(extra or ()),
            )
            self._next_id += 1
            self._jobs[job.id] = job
            # Keep the last hundred jobs; the rest are noise.
            if len(self._jobs) > 100:
                for old in sorted(self._jobs.values(), key=lambda j: j.id)[:20]:
                    if old.status in ("done", "failed", "cancelled"):
                        self._jobs.pop(old.id, None)
        self._persist(job)
        self._queue.put((job, fn))
        log.info("job #%s (%s) queued", job.id, kind)
        return job

    # ------------------------------------------------------------- workers
    def _worker(self) -> None:
        while self._running:
            try:
                item = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            job, fn = item
            if job is None or fn is None:
                break
            try:
                self._run(job, fn)
            except Exception as exc:  # noqa: BLE001
                log.exception("job #%s crashed", job.id)
                job.status = "failed"
                job.error = str(exc)[:300]
            finally:
                self._queue.task_done()

    def _run(self, job: Job, fn: Callable[[Job], Any]) -> None:
        if job.cancelled:
            job.status = "cancelled"
            job.finished_at = time.time()
            self._persist(job)
            return

        job.status = "running"
        job.started_at = time.time()
        self._persist(job)
        log.info("job #%s (%s) started", job.id, job.kind)

        def progress(text: str) -> None:
            job.report(text, self.notifier, self.progress_interval)

        try:
            outcome = fn(job, *job.extra)
        except JobCancelled:
            job.status = "cancelled"
            job.result = "cancelled"
            job.finished_at = time.time()
            self._persist(job)
            self._notify_final(job)
            return
        except Exception as exc:  # noqa: BLE001
            job.status = "failed"
            job.error = f"{type(exc).__name__}: {exc}"[:300]
            job.finished_at = time.time()
            log.exception("job #%s failed", job.id)
            self._persist(job)
            self._notify_final(job)
            return

        job.status = "done"
        job.result = str(outcome or "")[:2000]
        job.finished_at = time.time()
        self._persist(job)
        log.info("job #%s (%s) finished in %d ms", job.id, job.kind, job.elapsed_ms)
        self._notify_final(job)

    def _notify_final(self, job: Job) -> None:
        """Tell the conversation how the job ended."""
        if self.notifier is None or not job.thread_id:
            return
        if job.status == "done":
            text = job.result or f"job #{job.id} is done"
        elif job.status == "cancelled":
            text = f"🚫 job #{job.id} was cancelled"
        else:
            text = f"❌ job #{job.id} failed: {job.error}"
        try:
            self.notifier(job.thread_id, text)
        except Exception as exc:  # noqa: BLE001
            log.warning("could not post the result of job %s: %s", job.id, exc)

    # -------------------------------------------------------------- reading
    def list(self) -> list[Job]:
        with self._lock:
            return sorted(self._jobs.values(), key=lambda j: j.id, reverse=True)

    def get(self, job_id: int) -> Job | None:
        with self._lock:
            return self._jobs.get(int(job_id))

    def running_count(self) -> int:
        with self._lock:
            return sum(1 for j in self._jobs.values() if j.status in ("queued", "running"))

    def cancel(self, job_id: int) -> bool:
        job = self.get(job_id)
        if job is None:
            return False
        job.cancel()
        return True

    # ------------------------------------------------------------- persist
    def _persist(self, job: Job) -> None:
        """Remember the job in the database, so ``/jobs`` survives a restart."""
        if self.store is None:
            return
        try:
            self.store.save_job(job.as_dict())
        except Exception as exc:  # noqa: BLE001
            log.debug("could not save job %s: %s", job.id, exc)

