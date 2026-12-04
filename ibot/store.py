"""SQLite-backed state.

Everything the bot needs to remember across restarts lives here: which inbound
messages it has already handled, when it last replied to each conversation, and
the reply counters that back the rate caps.

The database is intentionally boring — one table of events plus a key/value
table — so it is easy to inspect with ``sqlite3`` when something looks wrong.
"""

from __future__ import annotations

import hashlib
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    kind        TEXT NOT NULL,
    thread_id   TEXT,
    fingerprint TEXT,
    detail      TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_events_fingerprint
    ON events(fingerprint) WHERE fingerprint IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_events_kind_ts ON events(kind, ts);
CREATE INDEX IF NOT EXISTS ix_events_thread ON events(thread_id, ts);

CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- A queue of work the bot should do later (reply to a mention, publish a
-- post at 09:00, like a comment). Survives restarts.
CREATE TABLE IF NOT EXISTS tasks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_ts  REAL NOT NULL,
    run_at      REAL NOT NULL,
    kind        TEXT NOT NULL,
    payload     TEXT,
    status      TEXT NOT NULL DEFAULT 'pending',
    attempts    INTEGER NOT NULL DEFAULT 0,
    last_error  TEXT,
    result      TEXT,
    fingerprint TEXT
);
CREATE INDEX IF NOT EXISTS ix_tasks_status_run_at ON tasks(status, run_at);
CREATE UNIQUE INDEX IF NOT EXISTS ux_tasks_fingerprint
    ON tasks(fingerprint) WHERE fingerprint IS NOT NULL;

-- An audit trail of every *visible* action (follow, like, story reply).
-- Nothing here is destructive, but you want to be able to see exactly what
-- the bot did to your account.
CREATE TABLE IF NOT EXISTS actions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    kind        TEXT NOT NULL,
    target      TEXT,
    detail      TEXT
);
CREATE INDEX IF NOT EXISTS ix_actions_kind_ts ON actions(kind, ts);
CREATE INDEX IF NOT EXISTS ix_actions_target ON actions(target, ts);

-- Activity seen on the account: who followed, who liked, who commented.
CREATE TABLE IF NOT EXISTS activity (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    kind        TEXT NOT NULL,
    username    TEXT,
    detail      TEXT,
    fingerprint TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_activity_fingerprint
    ON activity(fingerprint) WHERE fingerprint IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_activity_kind_ts ON activity(kind, ts);

-- The connections graph: who follows you and who you follow. A scan fills
-- it in, and every later question ("who does not follow me back?") is
-- answered from here instead of by walking the lists again.
CREATE TABLE IF NOT EXISTS connections (
    pk        TEXT PRIMARY KEY,
    username  TEXT NOT NULL DEFAULT '',
    full_name TEXT NOT NULL DEFAULT '',
    follower  INTEGER NOT NULL DEFAULT 0,
    following INTEGER NOT NULL DEFAULT 0,
    seen_at   REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_connections_flags ON connections(follower, following);

-- One row per scan, so the bot can say when the picture was last taken.
CREATE TABLE IF NOT EXISTS scans (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         REAL NOT NULL,
    kind       TEXT NOT NULL,
    user_id    TEXT,
    username   TEXT,
    count      INTEGER NOT NULL DEFAULT 0,
    engine     TEXT NOT NULL DEFAULT '',
    elapsed_ms INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_scans_ts ON scans(ts);

-- The background jobs. A job is a long command that runs beside the
-- inbox instead of inside it, so ``/jobs`` can show what is running.
CREATE TABLE IF NOT EXISTS jobs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         REAL NOT NULL,
    kind       TEXT NOT NULL,
    label      TEXT,
    thread_id  TEXT,
    status     TEXT NOT NULL DEFAULT 'queued',
    progress   TEXT,
    result     TEXT,
    error      TEXT
);
CREATE INDEX IF NOT EXISTS ix_jobs_ts ON jobs(ts);

-- Every message request the desk accepted. The thread id is the key, so a
-- request is never accepted twice even if Instagram keeps offering it.
CREATE TABLE IF NOT EXISTS accepted_requests (
    thread_id TEXT PRIMARY KEY,
    ts        REAL NOT NULL,
    username  TEXT,
    detail    TEXT
);
CREATE INDEX IF NOT EXISTS ix_accepted_ts ON accepted_requests(ts);
"""


def fingerprint_for(thread_id: str, sender: str, text: str) -> str:
    """Stable id for an inbound message.

    Includes the thread and sender so the same words in two different
    conversations are treated as two different messages, and collapses repeated
    copies of the identical message into one.
    """
    norm = " ".join((text or "").split()).lower()
    raw = f"{thread_id or ''}|{sender or ''}|{norm}"
    return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:32]


class Store:
    """Thread-safe wrapper around the SQLite state file."""

    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._migrate()
            self._conn.commit()

    # -------------------------------------------------------------- migrate
    def _migrate(self) -> None:
        """Add the columns that later versions of the bot need.

        SQLite cannot add a column with ``CREATE TABLE IF NOT EXISTS``, so
        an old database keeps the old shape. This adds the missing columns
        in place, which is all the schema ever needed — no data is touched.
        """
        wanted = {
            "scans": {
                "complete": "INTEGER NOT NULL DEFAULT 1",
            },
            "connections": {
                "is_private": "INTEGER NOT NULL DEFAULT 0",
                "is_verified": "INTEGER NOT NULL DEFAULT 0",
                "follower_rank": "INTEGER NOT NULL DEFAULT -1",
                "following_rank": "INTEGER NOT NULL DEFAULT -1",
            },
        }
        for table, columns in wanted.items():
            try:
                rows = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
            except sqlite3.Error:
                continue
            have = {str(row[1]) for row in rows}
            if not have:
                continue
            for name, spec in columns.items():
                if name in have:
                    continue
                try:
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {spec}")
                except sqlite3.Error as exc:
                    log_missing = f"could not add {table}.{name}: {exc}"
                    print(log_missing)

    # ------------------------------------------------------------------ events
    def has_fingerprint(self, fingerprint: str) -> bool:
        """True if this exact message has already been recorded."""
        if not fingerprint:
            return False
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM events WHERE fingerprint = ? LIMIT 1", (fingerprint,)
            ).fetchone()
        return row is not None

    def record(
        self,
        kind: str,
        thread_id: str | None = None,
        fingerprint: str | None = None,
        detail: str | None = None,
        ts: float | None = None,
    ) -> bool:
        """Insert an event. Returns False if the fingerprint was already present.

        The uniqueness check and the insert happen in one transaction so two
        concurrent pollers cannot both claim the same message.
        """
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT INTO events (ts, kind, thread_id, fingerprint, detail) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (ts if ts is not None else time.time(), kind, thread_id, fingerprint, detail),
                )
                self._conn.commit()
                return True
            except sqlite3.IntegrityError:
                self._conn.rollback()
                return False

    def count(self, kind: str, since: float, thread_id: str | None = None) -> int:
        """Count events of a kind since a timestamp."""
        with self._lock:
            if thread_id is None:
                row = self._conn.execute(
                    "SELECT COUNT(*) AS c FROM events WHERE kind = ? AND ts >= ?", (kind, since)
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT COUNT(*) AS c FROM events WHERE kind = ? AND ts >= ? AND thread_id = ?",
                    (kind, since, thread_id),
                ).fetchone()
        return int(row["c"]) if row else 0

    def last_ts(self, kind: str, thread_id: str | None = None) -> float | None:
        """Timestamp of the most recent matching event."""
        with self._lock:
            if thread_id is None:
                row = self._conn.execute(
                    "SELECT MAX(ts) AS t FROM events WHERE kind = ?", (kind,)
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT MAX(ts) AS t FROM events WHERE kind = ? AND thread_id = ?",
                    (kind, thread_id),
                ).fetchone()
        return row["t"] if row and row["t"] is not None else None

    def recent(self, kind: str, limit: int = 50) -> list[sqlite3.Row]:
        """Most recent events of a kind, newest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM events WHERE kind = ? ORDER BY ts DESC LIMIT ?", (kind, limit)
            ).fetchall()
        return list(rows)

    def prune(self, older_than_days: int = 30) -> int:
        """Delete old events. Returns the number of rows removed."""
        cutoff = time.time() - older_than_days * 86400
        with self._lock:
            cur = self._conn.execute("DELETE FROM events WHERE ts < ?", (cutoff,))
            self._conn.commit()
            return cur.rowcount or 0

    # ------------------------------------------------------------------- tasks

    def enqueue_task(
        self,
        kind: str,
        payload: dict | None = None,
        run_at: float | None = None,
        fingerprint: str | None = None,
    ) -> int | None:
        """Add a task to the queue.

        Returns the task id, or ``None`` when an identical task is already
        queued (same fingerprint) — so a rule that fires every poll does not
        pile up a hundred copies of the same job.
        """
        import json as _json

        now = time.time()
        with self._lock:
            if fingerprint:
                row = self._conn.execute(
                    "SELECT id FROM tasks WHERE fingerprint = ? AND status = 'pending' LIMIT 1",
                    (fingerprint,),
                ).fetchone()
                if row is not None:
                    return None
            cur = self._conn.execute(
                "INSERT INTO tasks (created_ts, run_at, kind, payload, status, fingerprint) "
                "VALUES (?, ?, ?, ?, 'pending', ?)",
                (
                    now,
                    float(run_at if run_at is not None else now),
                    kind,
                    _json.dumps(payload or {}, default=str),
                    fingerprint,
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def due_tasks(self, now: float | None = None, limit: int = 25) -> list[sqlite3.Row]:
        """Pending tasks whose time has come, oldest first."""
        moment = now if now is not None else time.time()
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tasks WHERE status = 'pending' AND run_at <= ? "
                "ORDER BY run_at ASC LIMIT ?",
                (moment, limit),
            ).fetchall()
        return list(rows)

    def pending_task_count(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS c FROM tasks WHERE status = 'pending'"
            ).fetchone()
        return int(row["c"]) if row else 0

    def list_tasks(self, limit: int = 50) -> list[sqlite3.Row]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tasks ORDER BY created_ts DESC LIMIT ?", (limit,)
            ).fetchall()
        return list(rows)

    def cancel_task(self, task_id: int) -> bool:
        """Cancel a queued task. Returns False when there was nothing to cancel."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE tasks SET status = 'cancelled' WHERE id = ? AND status = 'pending'",
                (int(task_id),),
            )
            self._conn.commit()
        return cur.rowcount > 0

    def clear_fingerprints(self, thread_id: str) -> int:
        """Forget the messages already seen in one conversation.

        Used by the ``/clear`` command when the bot answered something it
        should not have — the conversation can then be answered again from
        the next message onwards.
        """
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM events WHERE thread_id = ? AND fingerprint IS NOT NULL",
                (thread_id,),
            )
            self._conn.commit()
        return cur.rowcount

    def finish_task(
        self, task_id: int, status: str = "done", result: str | None = None, error: str | None = None
    ) -> None:
        """Close a task out."""
        with self._lock:
            self._conn.execute(
                "UPDATE tasks SET status = ?, result = ?, last_error = ?, "
                "attempts = attempts + 1 WHERE id = ?",
                (status, result, error, task_id),
            )
            self._conn.commit()

    # ----------------------------------------------------------------- actions

    def record_action(self, kind: str, target: str | None = None, detail: str | None = None) -> None:
        """Log a visible action (follow, like, story reply) for the audit trail."""
        with self._lock:
            self._conn.execute(
                "INSERT INTO actions (ts, kind, target, detail) VALUES (?, ?, ?, ?)",
                (time.time(), kind, target, detail),
            )
            self._conn.commit()

    def recent_actions(self, kind: str | None = None, limit: int = 50) -> list[sqlite3.Row]:
        """Recent actions, newest first."""
        with self._lock:
            if kind:
                rows = self._conn.execute(
                    "SELECT * FROM actions WHERE kind = ? ORDER BY ts DESC LIMIT ?", (kind, limit)
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM actions ORDER BY ts DESC LIMIT ?", (limit,)
                ).fetchall()
        return list(rows)

    # ---------------------------------------------------------------- activity

    def record_activity(
        self, kind: str, username: str | None = None, detail: str | None = None,
        fingerprint: str | None = None,
    ) -> bool:
        """Record an activity item. Returns False if it was already known."""
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT INTO activity (ts, kind, username, detail, fingerprint) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (time.time(), kind, username, detail, fingerprint),
                )
                self._conn.commit()
                return True
            except sqlite3.IntegrityError:
                self._conn.rollback()
                return False

    def recent_activity(self, kind: str | None = None, limit: int = 50) -> list[sqlite3.Row]:
        with self._lock:
            if kind:
                rows = self._conn.execute(
                    "SELECT * FROM activity WHERE kind = ? ORDER BY ts DESC LIMIT ?", (kind, limit)
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM activity ORDER BY ts DESC LIMIT ?", (limit,)
                ).fetchall()
        return list(rows)

    # ------------------------------------------------------------ connections

    def save_connections(self, kind: str, users: Iterable[dict], now: float | None = None) -> int:
        """Remember a batch of followers or following accounts.

        ``kind`` is ``followers`` or ``following``. The other flag is left
        alone, so a follower scan never wipes the "following" half of the
        picture.

        This one *adds*. Use :meth:`replace_connections` when the list is
        the whole truth and the accounts that are missing from it have to go.
        """
        return self._write_connections(kind, users, now, replace=False)

    def replace_connections(
        self, kind: str, users: Iterable[dict], now: float | None = None
    ) -> int:
        """Replace one half of the graph with a fresh list.

        The old half is cleared first. This is the difference between an
        accurate picture and a stale one: an account that unfollowed you
        yesterday is still sitting in the table as a follower, so the
        "who does not follow me back" answer is built on last week's
        picture and the bot unfollows people who never stopped following.

        The other half of the graph is not touched — a follower scan must
        not wipe what is known about who you follow.
        """
        return self._write_connections(kind, users, now, replace=True)

    def _write_connections(
        self,
        kind: str,
        users: Iterable[dict],
        now: float | None,
        replace: bool,
    ) -> int:
        followers = kind.startswith("follow") and kind.endswith("ers")
        column = "follower" if followers else "following"
        rank_column = "follower_rank" if followers else "following_rank"
        stamp = now if now is not None else time.time()
        rows = []
        for rank, user in enumerate(users or []):
            pk = str(user.get("pk") or user.get("user_id") or "")
            if not pk:
                continue
            rows.append(
                (
                    pk,
                    str(user.get("username") or ""),
                    str(user.get("full_name") or ""),
                    1 if user.get("is_private") else 0,
                    1 if user.get("is_verified") else 0,
                    1 if followers else 0,
                    1 if not followers else 0,
                    rank if followers else -1,
                    rank if not followers else -1,
                    stamp,
                )
            )
        if not rows and not replace:
            return 0
        with self._lock:
            if replace:
                # Everybody who was in the old list and is not in the new
                # one is no longer part of it.
                self._conn.execute(f"UPDATE connections SET {column}=0")
            if rows:
                # Only the columns of *this* side are written. The other
                # side of the graph keeps whatever the last scan found.
                self._conn.executemany(
                    "INSERT INTO connections (pk, username, full_name, is_private, "
                    "is_verified, follower, following, follower_rank, following_rank, seen_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(pk) DO UPDATE SET "
                    "username=excluded.username, full_name=excluded.full_name, "
                    "is_private=excluded.is_private, is_verified=excluded.is_verified, "
                    f"{column}=excluded.{column}, {rank_column}=excluded.{rank_column}, "
                    "seen_at=excluded.seen_at",
                    rows,
                )
            self._conn.commit()
        return len(rows)

    def connections(self, flag: str = "nonfollowers") -> list[dict]:
        """The connections graph.

        ``flag`` is one of ``nonfollowers`` (we follow, they do not),
        ``fans`` (they follow, we do not), ``mutuals`` (both) or ``all``.
        """
        query = {
            "nonfollowers": "SELECT * FROM connections WHERE following=1 AND follower=0",
            "fans": "SELECT * FROM connections WHERE follower=1 AND following=0",
            "mutuals": "SELECT * FROM connections WHERE follower=1 AND following=1",
            "followers": "SELECT * FROM connections WHERE follower=1",
            "following": "SELECT * FROM connections WHERE following=1",
            "all": "SELECT * FROM connections",
        }.get(flag, "SELECT * FROM connections")
        with self._lock:
            rows = self._conn.execute(f"{query} ORDER BY username").fetchall()
        return [dict(row) for row in rows]

    def connection_counts(self) -> dict:
        """How big the graph is, in one line."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS total, "
                "SUM(follower) AS followers, SUM(following) AS following "
                "FROM connections"
            ).fetchone()
        return {
            "total": int(row["total"] or 0),
            "followers": int(row["followers"] or 0),
            "following": int(row["following"] or 0),
        }

    def record_scan(
        self,
        kind: str,
        count: int,
        engine: str = "",
        elapsed_ms: int = 0,
        user_id: str = "",
        username: str = "",
        complete: bool = True,
    ) -> None:
        """Note that a scan happened.

        ``complete`` says whether the list that was walked was the whole
        list. An incomplete scan is recorded as such, so the graph is not
        treated as the truth when the walk was cut short.
        """
        with self._lock:
            self._conn.execute(
                "INSERT INTO scans (ts, kind, user_id, username, count, engine, elapsed_ms, complete) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    time.time(),
                    kind,
                    user_id,
                    username,
                    int(count),
                    engine,
                    int(elapsed_ms),
                    1 if complete else 0,
                ),
            )
            self._conn.commit()

    def last_scan(self, kind: str | None = None) -> dict | None:
        """The most recent scan."""
        with self._lock:
            if kind:
                row = self._conn.execute(
                    "SELECT * FROM scans WHERE kind = ? ORDER BY ts DESC LIMIT 1", (kind,)
                ).fetchone()
            else:
                row = self._conn.execute("SELECT * FROM scans ORDER BY ts DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------------ jobs
    def save_job(self, job: dict[str, Any]) -> None:
        """Remember a background job."""
        with self._lock:
            self._conn.execute(
                "INSERT INTO jobs (ts, kind, label, thread_id, status, progress, result, error) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET "
                "status=excluded.status, progress=excluded.progress, "
                "result=excluded.result, error=excluded.error",
                (
                    float(job.get("created_at") or time.time()),
                    str(job.get("kind") or ""),
                    str(job.get("label") or ""),
                    str(job.get("thread_id") or ""),
                    str(job.get("status") or "queued"),
                    str(job.get("progress") or ""),
                    str(job.get("result") or ""),
                    str(job.get("error") or ""),
                ),
            )
            self._conn.commit()

    def list_jobs(self, limit: int = 20) -> list[dict[str, Any]]:
        """The most recent jobs, newest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs ORDER BY ts DESC, id DESC LIMIT ?", (int(limit),)
            ).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------ accepted requests
    def record_request_accepted(
        self, thread_id: str, username: str = "", detail: str = ""
    ) -> None:
        """Write down that a message request was accepted."""
        if not thread_id:
            return
        with self._lock:
            self._conn.execute(
                "INSERT INTO accepted_requests (thread_id, ts, username, detail) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(thread_id) DO UPDATE SET "
                "ts=excluded.ts, username=excluded.username, detail=excluded.detail",
                (str(thread_id), time.time(), str(username or ""), str(detail or "")),
            )
            self._conn.commit()

    def request_accepted(self, thread_id: str) -> bool:
        """True when this request was already accepted."""
        if not thread_id:
            return False
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM accepted_requests WHERE thread_id = ? LIMIT 1", (str(thread_id),)
            ).fetchone()
        return row is not None

    def accepted_requests(self, limit: int = 50) -> list[dict[str, Any]]:
        """The accepted requests, newest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM accepted_requests ORDER BY ts DESC LIMIT ?", (int(limit),)
            ).fetchall()
        return [dict(row) for row in rows]

    # ---------------------------------------------------------------------- kv

    def kv_get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def kv_set(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO kv (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass


def day_start(now: float | None = None) -> float:
    """Midnight (local time) of the current day, as a unix timestamp."""
    now = now if now is not None else time.time()
    lt = time.localtime(now)
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))


def hour_start(now: float | None = None) -> float:
    now = now if now is not None else time.time()
    lt = time.localtime(now)
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, lt.tm_hour, 0, 0, 0, 0, -1))


def iter_recent(rows: Iterable[sqlite3.Row], key: str = "ts") -> Iterable[float]:
    for row in rows:
        yield float(row[key])
