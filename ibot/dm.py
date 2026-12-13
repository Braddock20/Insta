"""The command loop.

This is the heart of the bot: it reads the note-to-self conversation over
the API, works out which messages are new, and runs the commands in them.

The bot used to live in a customer inbox as well — it answered messages,
had a reply book and an AI behind it. All of that is gone. What is left
is a conversation with yourself, where every message is a command about
who follows whom.

Three things make it safe to leave running unattended:

* **Fingerprints.** Every inbound message is hashed and stored, so a restart
  never runs the same command twice — the command is not lost when the
  process dies mid-way, and a command is not run twice when Instagram
  returns the same thread on the next poll.

* **The self thread is cached.** The first poll finds the note-to-self
  conversation; every poll after that reads that one conversation by id.
  One request, not twenty.

* **Commands run in parallel.** Several commands in one message do not
  wait for each other.
"""

from __future__ import annotations

import hashlib
import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from . import log
from .client.base import Message, Thread
from .guardrails import Guardrails

log = log.get(__name__)


@dataclass
class PollResult:
    """What one pass over the conversation produced."""

    threads_seen: int = 0
    inbound: int = 0
    replied: int = 0
    blocked: int = 0
    failed: int = 0
    skipped: int = 0
    commands: int = 0
    # True when the session itself is gone — not a rate limit, not a
    # refusal, but "log in again". The watch loop has to know.
    needs_reauth: bool = False
    errors: list[str] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def summary(self) -> str:
        return (
            f"threads={self.threads_seen} inbound={self.inbound} replied={self.replied} "
            f"blocked={self.blocked} failed={self.failed} skipped={self.skipped} "
            f"commands={self.commands}"
        )


def fingerprint_for(thread_id: str, sender: str, message_id: str, text: str) -> str:
    """Stable identity of an inbound message.

    The **message id** is the identity. Instagram gives every direct message
    a unique id, and it is the same id whether the message arrives over the
    push channel or comes out of the inbox API — so it is the one field the
    two paths agree on. The thread and the sender are only used for a
    message that arrives without an id.
    """
    if message_id:
        raw = f"msg|{message_id}".encode("utf-8")
    else:
        raw = f"{thread_id}|{sender}|{message_id}|{text}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:32]


class DMBot:
    """Polls the note-to-self conversation and runs the commands in it."""

    def __init__(
        self,
        client,
        cfg,
        store,
        guardrails: Guardrails,
        command_router=None,
        risk=None,
    ):
        self.client = client
        self.cfg = cfg
        self.store = store
        self.guardrails = guardrails
        self.commands = command_router
        self.risk = risk
        self._marker = str(self.cfg.get("reply.marker", "") or "")
        # Set when a message arrives over the push channel, so the poll loop
        # can wake up immediately instead of waiting for the next tick.
        self.wake = threading.Event()
        self.pushed = 0
        # Pushed messages are handled by a worker so that the reply delay
        # never blocks the push channel from reading.
        self._push_queue: queue.Queue = queue.Queue()
        self._worker: threading.Thread | None = None
        self._push_lock = threading.Lock()
        self._push_done = 0
        # The id of the note-to-self conversation, once it is known.
        self._self_thread_id = ""

    # -------------------------------------------------------------- helpers
    def _quiet_until(self) -> float:
        """A quiet period set by ``/quiet``."""
        if self.store is None:
            return 0.0
        try:
            return float(self.store.kv_get("quiet_until", 0) or 0)
        except (TypeError, ValueError):
            return 0.0

    def _decorate(self, text: str) -> str:
        return f"{self._marker} {text}".strip() if self._marker else text

    def _own_id(self) -> str:
        try:
            return self.client.own_user_id
        except Exception:  # noqa: BLE001
            return ""

    def _remembered_thread_id(self) -> str:
        if self._self_thread_id:
            return self._self_thread_id
        if self.store is None:
            return ""
        try:
            self._self_thread_id = str(self.store.kv_get("dm:self_thread_id", "") or "")
        except Exception:  # noqa: BLE001
            self._self_thread_id = ""
        return self._self_thread_id

    def _remember_thread_id(self, thread_id: str) -> None:
        if not thread_id or thread_id == self._self_thread_id:
            return
        self._self_thread_id = thread_id
        if self.store is not None:
            try:
                self.store.kv_set("dm:self_thread_id", thread_id)
            except Exception:  # noqa: BLE001
                pass

    # ---------------------------------------------------------------- prime
    def prime(self) -> int:
        """Record everything in the conversation as seen without running it.

        Run this on the first start so the bot does not act on a backlog of
        commands from before it existed.
        """
        count = 0
        thread = self._self_thread()
        for msg in (thread.messages if thread else []):
            fp = fingerprint_for(thread.id, msg.user_id, msg.id, msg.text)
            if self.guardrails.record_inbound(thread.id, fp, detail="primed"):
                count += 1
        log.info("primed %d messages", count)
        return count

    def _self_thread(self) -> Thread | None:
        """The note-to-self conversation — the only one the bot reads."""
        known = self._remembered_thread_id()
        if known:
            try:
                thread = self.client.thread(known)
            except Exception:  # noqa: BLE001
                thread = None
            if thread is not None:
                return thread

        amount = int(self.cfg.get("behaviour.thread_count", 20) or 20)
        threads = self.client.threads(amount=amount)
        for thread in threads:
            if thread.is_self:
                self._remember_thread_id(thread.id)
                return thread
        return None

    # ----------------------------------------------------------------- poll
    def poll_once(self) -> PollResult:
        """One pass over the conversation."""
        result = PollResult()
        own_id = self._own_id()

        try:
            thread = self._self_thread()
        except Exception as exc:  # noqa: BLE001
            result.errors.append(f"inbox: {exc}")
            result.needs_reauth = bool(getattr(exc, "needs_reauth", False))
            if result.needs_reauth:
                log.error(
                    "the session is gone (%s) — the bot will wait for a new one",
                    exc,
                )
            else:
                log.error("could not read the conversation: %s", exc)
            return result

        if thread is None:
            result.errors.append("the note-to-self conversation was not found")
            return result

        result.threads_seen = 1

        commands: list[tuple[Thread, Message]] = []
        for msg in sorted(thread.messages, key=lambda m: m.timestamp or 0):
            if msg.is_self or (own_id and msg.user_id == own_id):
                commands.append((thread, msg))

        if commands:
            def run_command(item: tuple[Thread, Message]) -> None:
                thread, msg = item
                try:
                    self._handle_command(thread, msg, result)
                except Exception as exc:  # noqa: BLE001
                    log.error("command %r failed: %s", msg.text, exc)

            workers = int(self.cfg.get("speed.commands_parallel", 16) or 16)
            if workers > 1 and len(commands) > 1:
                with ThreadPoolExecutor(max_workers=min(workers, len(commands))) as pool:
                    list(pool.map(run_command, commands))
            else:
                for item in commands:
                    run_command(item)

        return result

    # ------------------------------------------------------------- handlers
    def handle_realtime(self, push) -> None:
        """Queue a message that arrived over the push channel.

        The push payload already carries the text, the thread and the
        sender, so the bot can answer without reading the conversation at
        all.

        The work is handed to a worker thread rather than done here: the
        reply delay means this call can take a minute, and the push
        channel must keep reading while it waits.
        """
        self.pushed += 1
        self.wake.set()
        self._ensure_worker()
        self._push_queue.put(push)

    def drain(self, timeout: float = 2.0) -> None:
        """Wait until everything that arrived over the push channel is done."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._push_lock:
                if self._push_done >= self.pushed:
                    return
            time.sleep(0.01)

    def _ensure_worker(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        self._worker = threading.Thread(target=self._push_worker, name="push-worker", daemon=True)
        self._worker.start()

    def _push_worker(self) -> None:
        while True:
            push = self._push_queue.get()
            try:
                self._process_push(push)
            except Exception as exc:  # noqa: BLE001
                log.exception("the push handler failed: %s", exc)

    def _process_push(self, push) -> None:
        try:
            self._handle_push(push)
        finally:
            with self._push_lock:
                self._push_done += 1

    def _handle_push(self, push) -> None:
        if not str(getattr(push, "message_id", "") or "").strip():
            # Without an id there is no way to tell this message apart from
            # the copy the inbox hands over on the next poll. Leave it to the
            # poll — a command must never run twice.
            log.info("a push message arrived without an id — leaving it to the poll")
            return
        own_id = self._own_id()
        is_self = bool(push.is_self) or bool(own_id and push.user_id == own_id)

        thread = Thread(id=push.thread_id, title="", usernames=[], user_ids=[])
        msg = Message(
            id=push.message_id,
            thread_id=push.thread_id,
            text=push.text,
            user_id=push.user_id,
            username="",
            timestamp=push.timestamp,
            is_self=is_self,
        )
        result = PollResult()
        if is_self:
            self._handle_command(thread, msg, result)
        else:
            # Somebody else wrote to us. The bot does not answer people.
            log.info("a message from %s was ignored — this bot only takes commands", push.user_id)

    def _handle_command(self, thread: Thread, msg: Message, result: PollResult) -> None:
        """A message from yourself is a command."""
        if self.commands is None:
            return
        text = (msg.text or "").strip()
        if not text.startswith("/"):
            return
        if self._quiet_until() > time.time():
            log.info("quiet period: not running %r", text[:60])
            result.skipped += 1
            return

        fp = fingerprint_for(thread.id, msg.user_id, msg.id, msg.text)
        if not self.guardrails.record_inbound(thread.id, fp, detail="command"):
            result.skipped += 1
            return
        try:
            answer = self.commands.run(text, thread)
        except Exception as exc:  # noqa: BLE001
            log.error("command %r failed: %s", text, exc)
            answer = f"❌ that command failed: {exc}"
        with result.lock:
            result.commands += 1
        if not answer:
            return

        # Support CommandResult (text + optional JSON/file attachments).
        # A plain string is the answer itself — it has no ``.text`` attribute.
        if hasattr(answer, "text"):
            body = getattr(answer, "text", "") or ""
            files = list(getattr(answer, "files", None) or [])
        else:
            body = str(answer)
            files = []
        if body:
            self.client.send_text(thread.id, self._decorate(str(body)))
            result.replied += 1
        for path in files:
            try:
                self.client.send_file(thread.id, path)
            except Exception as exc:  # noqa: BLE001
                log.warning("could not attach file %s: %s", path, exc)
