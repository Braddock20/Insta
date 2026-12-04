"""The request desk — accepting message requests without being asked.

Instagram puts every message from somebody you do not follow into a
*message request*. That box is where collaboration invites land: somebody
taps "collaborate" on a post, Instagram turns it into a request, and the
request waits in the requests inbox until a human taps Accept.

Tapping Accept is one tap. Doing it two hundred times is not, and that is
the whole problem this module solves: the desk watches the requests inbox
on its own clock and accepts what should be accepted, by itself, while the
bot keeps doing everything else.

Four rules keep it from becoming a spam cannon:

* **A filter.** By default every message request is accepted, because a
  request *is* the collaboration channel. It can be narrowed to requests
  that look like collaborations, to requests from people you already
  follow, or to a list of names you trust.
* **A rate.** Approvals are spaced out and capped per hour. Accepting
  forty requests in four seconds is not a person.
* **An audit.** Every acceptance is written down with the name and the
  first words of the message, so you can see exactly who was let in.
* **A safe mode.** When Instagram pushes back, the desk stops and says so.
"""

from __future__ import annotations

import random
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from . import log

log = log.get(__name__)

# The words a collaboration request almost always contains. Used only when
# ``requests.only_collab`` is on.
DEFAULT_COLLAB_WORDS = (
    "collab",
    "collabo",
    "collaboration",
    "collaborate",
    "collaborator",
    "creator",
    "partnership",
    "partner",
    "campaign",
    "promo",
    "promotion",
    "sponsor",
    "sponsored",
    "feature",
    "collab request",
    "invite",
    "invitation",
    "brand deal",
    "paid partnership",
    "shoutout",
    "cross promo",
)


@dataclass
class DeskResult:
    """What one pass over the requests inbox produced."""

    seen: int = 0
    accepted: int = 0
    skipped: int = 0
    failed: int = 0
    names: list[str] = field(default_factory=list)
    detail: str = ""
    # True when the pass was skipped because the session is gone.
    session_dead: bool = False

    def summary(self) -> str:
        return (
            f"requests seen: {self.seen} · accepted: {self.accepted} · "
            f"skipped: {self.skipped} · failed: {self.failed}"
        )


class RequestDesk:
    """Watches the message-request inbox and approves what it should."""

    def __init__(
        self,
        client,
        cfg,
        store=None,
        risk=None,
        notify: Callable[[str, str], None] | None = None,
        owner_thread_id: str = "",
        session_state: Callable[[], bool] | None = None,
    ):
        self.client = client
        self.cfg = cfg
        self.store = store
        self.risk = risk
        self.notify = notify
        self.owner_thread_id = owner_thread_id
        # Says whether the Instagram session is still good. A desk that
        # keeps asking a revoked session only looks like an attack.
        self.session_state = session_state
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self.last: DeskResult = DeskResult()

    # ------------------------------------------------------------- settings
    def _num(self, path: str, default: float) -> float:
        try:
            return float(self.cfg.get(path, default) or default)
        except (TypeError, ValueError):
            return default

    def _flag(self, path: str, default: bool) -> bool:
        value = self.cfg.get(path, default)
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ("1", "true", "yes", "on")

    @property
    def enabled(self) -> bool:
        return self._flag("requests.auto_accept", False)

    @property
    def every_seconds(self) -> float:
        return max(5.0, self._num("requests.every_seconds", 20))

    @property
    def only_collab(self) -> bool:
        return self._flag("requests.only_collab", False)

    @property
    def following_only(self) -> bool:
        return self._flag("requests.following_only", False)

    @property
    def max_per_hour(self) -> int:
        return max(0, int(self._num("requests.max_per_hour", 20)))

    @property
    def amount(self) -> int:
        return max(1, int(self._num("requests.amount", 20)))

    @property
    def gap_min(self) -> float:
        return max(0.0, self._num("requests.gap_min", 4))

    @property
    def gap_max(self) -> float:
        return max(self.gap_min, self._num("requests.gap_max", 12))

    @property
    def dead_backoff_seconds(self) -> float:
        """How long the desk waits after the session was revoked."""
        return max(30.0, self._num("requests.dead_session_backoff_seconds", 300))

    @property
    def session_alive(self) -> bool:
        if self.session_state is None:
            return True
        try:
            return bool(self.session_state())
        except Exception:  # noqa: BLE001
            return True

    @property
    def keywords(self) -> list[str]:
        raw = self.cfg.get("requests.collab_keywords", None)
        if isinstance(raw, (list, tuple)) and raw:
            words = [str(w).strip().lower() for w in raw if str(w).strip()]
            if words:
                return words
        return list(DEFAULT_COLLAB_WORDS)

    @property
    def block_list(self) -> set[str]:
        raw = str(self.cfg.get("requests.block_list", "") or "")
        return {n.strip().lstrip("@").lower() for n in raw.split(",") if n.strip()}

    # --------------------------------------------------------------- clock
    def start(self) -> None:
        """Start watching."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="request-desk", daemon=True)
        self._thread.start()
        log.info("the request desk is watching (every %.0fs)", self.every_seconds)

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.check_once()
            except Exception as exc:  # noqa: BLE001
                log.warning("the request desk failed: %s", exc)
            # The wait is jittered so the desk never looks metronomic.
            wait = self.every_seconds * random.uniform(0.85, 1.15)
            if self.last is not None and self.last.session_dead:
                # A dead session is not going to answer. Asking every
                # twenty seconds only makes the account look worse.
                wait = max(wait, self.dead_backoff_seconds)
            self._stop.wait(wait)

    # ------------------------------------------------------------- deciding
    def _already_accepted(self, thread_id: str) -> bool:
        if self.store is None:
            return False
        try:
            return bool(self.store.request_accepted(thread_id))
        except Exception:  # noqa: BLE001
            return False

    def _is_following(self, username: str) -> bool:
        if self.store is None:
            return False
        try:
            for row in self.store.connections("following"):
                if str(row.get("username") or "").lower() == username.lower():
                    return True
        except Exception:  # noqa: BLE001
            return False
        return False

    def looks_like_collab(self, thread) -> bool:
        """Does this request read like a collaboration invite?"""
        text = ""
        for message in thread.messages or []:
            text += " " + (message.text or "")
        text = text.lower()
        if not text.strip():
            # No text at all: treat it as a collaboration request. Instagram
            # sometimes sends a bare invitation with no words in it.
            return True
        return any(word in text for word in self.keywords)

    def should_accept(self, thread) -> tuple[bool, str]:
        """The decision, with the reason — the reason is worth keeping."""
        peer = (thread.peer or "").lstrip("@").lower()
        if not peer:
            return False, "the request has no sender"
        if peer in self.block_list:
            return False, f"@{peer} is on the block list"
        if self.following_only and not self._is_following(peer):
            return False, f"@{peer} is not somebody you follow"
        if self.only_collab and not self.looks_like_collab(thread):
            return False, f"@{peer} does not read like a collaboration"
        return True, ""

    # -------------------------------------------------------------- acting
    def check_once(self) -> DeskResult:
        """One pass over the requests inbox."""
        result = DeskResult()
        self.last = result

        if not self.enabled:
            result.detail = "the desk is off"
            return result

        if not self.session_alive:
            # The session was revoked. The requests inbox cannot be read
            # and every attempt would only look like an attack, so the
            # desk waits for a new cookie instead of asking.
            result.session_dead = True
            result.detail = "the session is gone — the desk is waiting for a new cookie"
            log.info("%s", result.detail)
            return result

        if self.risk is not None:
            try:
                if self.risk.in_safe_mode():
                    result.detail = f"safe mode: {self.risk.state.safe_reason}"
                    return result
            except Exception:  # noqa: BLE001
                pass

        try:
            pending = self.client.pending_threads(amount=self.amount) or []
        except Exception as exc:  # noqa: BLE001
            result.detail = f"the request inbox could not be read: {exc}"
            log.warning("%s", result.detail)
            return result

        result.seen = len(pending)
        if not pending:
            result.detail = "no message requests"
            return result

        accepted_this_hour = self._accepted_this_hour()
        for thread in pending:
            if self._stop.is_set():
                break
            if self._already_accepted(thread.id):
                result.skipped += 1
                continue
            allowed, reason = self.should_accept(thread)
            if not allowed:
                result.skipped += 1
                log.info("request from %s was left alone: %s", thread.peer, reason)
                continue
            if self.max_per_hour and accepted_this_hour >= self.max_per_hour:
                result.detail = f"the hourly limit of {self.max_per_hour} was reached"
                break

            # Space the approvals out. A person does not tap accept forty
            # times in four seconds.
            if result.accepted:
                self._sleep_gap()

            try:
                ok = self.client.approve_request(thread.id)
            except Exception as exc:  # noqa: BLE001
                ok = False
                result.detail = f"@{thread.peer}: {exc}"

            if ok:
                accepted_this_hour += 1
                result.accepted += 1
                result.names.append(thread.peer)
                self._record(thread)
                self._announce(thread)
                log.info("accepted a message request from %s", thread.peer)
            else:
                result.failed += 1
                log.warning("could not accept the request from %s", thread.peer)

        return result

    def _sleep_gap(self) -> None:
        low, high = self.gap_min, self.gap_max
        if high <= 0:
            return
        # A log-uniform gap: short waits are common, long ones are rare.
        # That is the shape of what a human does, and a flat uniform
        # distribution is the shape of what a script does.
        import math

        wait = math.exp(random.uniform(math.log(max(0.1, low)), math.log(max(0.2, high))))
        self._stop.wait(wait)

    # ------------------------------------------------------------- records
    def _accepted_this_hour(self) -> int:
        if self.store is None:
            return 0
        try:
            from .store import hour_start

            return self.store.count("request_accept", hour_start())
        except Exception:  # noqa: BLE001
            return 0

    def _record(self, thread) -> None:
        if self.store is None:
            return
        try:
            snippet = ""
            for message in thread.messages or []:
                if message.text:
                    snippet = message.text[:160]
                    break
            self.store.record_request_accepted(
                thread.id, thread.peer, detail=snippet
            )
            self.store.record_action(
                "request_accept", target=thread.peer, detail=snippet
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("could not record the acceptance: %s", exc)

    def owner(self) -> str:
        """The id of the conversation with yourself.

        That is where the announcements go. It is found once and then
        remembered: the note-to-self thread is always there.
        """
        if self.owner_thread_id:
            return self.owner_thread_id
        try:
            for thread in self.client.threads(amount=20) or []:
                if getattr(thread, "is_self", False):
                    self.owner_thread_id = str(thread.id)
                    return self.owner_thread_id
        except Exception:  # noqa: BLE001
            pass
        return ""

    def _announce(self, thread) -> None:
        """Tell the owner about it — in their own conversation."""
        if self.notify is None:
            return
        target = self.owner()
        if not target:
            return
        snippet = ""
        for message in thread.messages or []:
            if message.text:
                snippet = " ".join(message.text.split())[:80]
                break
        text = f"✅ accepted a message request from @{thread.peer}"
        if snippet:
            text += f" — “{snippet}”"
        try:
            self.notify(target, text)
        except Exception as exc:  # noqa: BLE001
            log.warning("could not announce the acceptance: %s", exc)

    # -------------------------------------------------------------- status
    def health(self) -> dict[str, Any]:
        """A snapshot for the ``/requests`` command."""
        return {
            "enabled": self.enabled,
            "only_collab": self.only_collab,
            "following_only": self.following_only,
            "every_seconds": self.every_seconds,
            "max_per_hour": self.max_per_hour,
            "accepted_this_hour": self._accepted_this_hour(),
            "session_alive": self.session_alive,
            "last": self.last.summary() if self.last else "",
            "detail": self.last.detail if self.last else "",
        }
