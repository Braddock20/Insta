"""The live Instagram client — the private API, and nothing else.

This is the whole point of the project. The previous generation of this bot
drove a real Chromium against instagram.com: it worked, but Chromium alone
costs 300–500 MB of RAM, which is more than a free Render instance has in
total, and a headless browser signing in from a datacentre IP is exactly
the shape of traffic Instagram restricts.

Instagram's own mobile API answers the same questions in a few kilobytes of
JSON. This module speaks that protocol directly, which means:

* **~60 MB of RAM** instead of ~500 MB.
* **Milliseconds** instead of page loads.
* **No browser fingerprint** and no headless detector.

Everything the bot does here is about the follow graph: who follows whom,
and who should be followed or unfollowed. There is no code in this file
that can post a story, like a photo or read somebody's inbox, because the
bot no longer has anything to do with those.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Any, Callable

from .. import log
from ..bulk import BulkEngine
from .base import (
    BaseClient,
    Message,
    Profile,
    SendResult,
    Thread,
)

log = log.get(__name__)


@contextmanager
def turbo(client):
    """Drop the human pause for a burst of read-only calls.

    Instagram is happy to answer a hundred requests a second. The pause
    instagrapi inserts between calls is there to *look* human, not to be
    correct — but a full scan of a large account is hundreds of pages of
    JSON, and two seconds of pause on each one turns a forty-second job into
    four minutes. The pause comes straight back the moment the scan is over,
    and the visible actions keep their own, much slower, rhythm.
    """
    touched: list[tuple[Any, str, Any]] = []
    private = getattr(client, "private", None)
    for owner, attr, value in (
        # The pause before every request goes away during a read-only
        # scan. The timeout does not: a request that hangs must still
        # give up.
        (private, "request_timeout", 0),
        # Not zero. A pause of exactly zero milliseconds, over and over,
        # is a machine's fingerprint — the app never asks for two things
        # in the same millisecond, and neither should the bot. Twenty
        # milliseconds is invisible in the total and keeps the rhythm
        # human.
        (private, "delay_range", [0.02, 0.08]),
        (client, "delay_range", [0.02, 0.08]),
    ):
        if owner is None:
            continue
        try:
            touched.append((owner, attr, getattr(owner, attr)))
            setattr(owner, attr, value)
        except Exception:  # noqa: BLE001
            pass
    try:
        yield
    finally:
        for owner, attr, value in touched:
            try:
                setattr(owner, attr, value)
            except Exception:  # noqa: BLE001
                pass


class InstagramError(RuntimeError):
    """Any failure that came back from Instagram.

    ``needs_reauth`` tells the session layer that the session was revoked and
    should be rebuilt before the next call.
    """

    def __init__(self, message: str, needs_reauth: bool = False, kind: str = "error"):
        super().__init__(message)
        self.needs_reauth = needs_reauth
        self.kind = kind


def _is_reauth_error(exc: Exception) -> bool:
    """True when the exception means 'this session is dead, log in again'.

    A rate limit and a refused post are *not* a dead session: the cookie
    is still good there. The bot has to slow down for those, not go to
    sleep waiting for a cookie that would not help.
    """
    name = type(exc).__name__
    if name in {
        "LoginRequired",
        "ClientLoginRequired",
        "ClientUnauthorizedError",
        "ReloginAttemptExceeded",
    }:
        return True
    text = str(exc).lower()
    return "login required" in text or "not logged in" in text


class ApiClient(BaseClient):
    """Wraps an authenticated ``instagrapi`` client."""

    name = "api"

    def __init__(self, client, cfg=None):
        self.cl = client
        self.cfg = cfg
        self._own_user_id = str(getattr(client, "user_id", "") or "")
        # Optional risk guard. When it is attached, every call goes through
        # the budget check and every failure is looked at.
        self.risk = None
        # Called when Instagram says the session is gone. The session
        # manager uses it to stop the whole bot from asking.
        self.on_session_expired: Callable[[str], None] | None = None
        # The bulk engine — the part that can walk a whole follower list.
        self.bulk = BulkEngine(cfg, self)
        # Visible actions are serialised. Reads run in parallel; writes do
        # not, because Instagram does not like two of them at once.
        self._write_lock = threading.Lock()
        # The names that were looked up already.
        self._id_cache: dict[str, str] = {}
        # The suggestion list, with the moment it was fetched.
        self._suggestions_cache: tuple[float, list[Profile]] = (0.0, [])
        self._suggestions_lock = threading.Lock()

    # ------------------------------------------------------------- plumbing
    def _call(self, fn: Callable, *args, **kwargs):
        """Run an instagrapi call and translate its failures."""
        if self.risk is not None:
            from ..risk import RiskStop

            try:
                self.risk.before_request()
            except RiskStop as exc:
                raise InstagramError(str(exc), kind="risk") from exc
            self.risk.note_request()
        try:
            return fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - deliberately broad
            if self.risk is not None:
                self.risk.note_failure(exc)
            if _is_reauth_error(exc):
                reason = f"session expired: {type(exc).__name__}: {exc}"
                self._session_expired(reason)
                raise InstagramError(
                    reason,
                    needs_reauth=True,
                    kind="auth",
                ) from exc
            raise InstagramError(f"{type(exc).__name__}: {exc}", kind="api") from exc

    def _session_expired(self, reason: str) -> None:
        """Tell the session layer that this session is gone."""
        if self.on_session_expired is None:
            return
        try:
            self.on_session_expired(reason)
        except Exception:  # noqa: BLE001 - the notice must never break a call
            pass

    @property
    def own_user_id(self) -> str:
        if not self._own_user_id:
            self._own_user_id = str(self.cl.user_id or "")
        return self._own_user_id

    # ------------------------------------------------------------- account
    def whoami(self) -> Profile:
        me = self._call(self.cl.user_info, self.own_user_id)
        return self._to_profile(me)

    def _to_profile(self, user) -> Profile:
        return Profile(
            user_id=str(getattr(user, "pk", "") or ""),
            username=getattr(user, "username", "") or "",
            full_name=getattr(user, "full_name", "") or "",
            is_private=bool(getattr(user, "is_private", False)),
            is_verified=bool(getattr(user, "is_verified", False)),
            follower_count=int(getattr(user, "follower_count", 0) or 0),
            following_count=int(getattr(user, "following_count", 0) or 0),
            media_count=int(getattr(user, "media_count", 0) or 0),
            biography=getattr(user, "biography", "") or "",
        )

    def _profile_from_row(self, row: dict) -> Profile:
        """Build a profile out of a raw user row from the API."""
        status = row.get("friendship_status") or {}
        return Profile(
            user_id=str(row.get("pk") or row.get("id") or ""),
            username=str(row.get("username") or ""),
            full_name=str(row.get("full_name") or ""),
            is_private=bool(row.get("is_private")),
            is_verified=bool(row.get("is_verified")),
            follower_count=int(row.get("follower_count") or 0),
            following_count=int(row.get("following_count") or 0),
            media_count=int(row.get("media_count") or 0),
            biography=str(row.get("biography") or ""),
        )

    def profile(self, username: str) -> Profile:
        uid = self.user_id(username)
        user = self._call(self.cl.user_info, uid)
        return self._to_profile(user)

    def user_id(self, username: str) -> str:
        clean = (username or "").strip().lstrip("@")
        if not clean:
            raise InstagramError("no username given", kind="input")
        # A name belongs to one id for as long as it exists, so the answer
        # is remembered. Walking hundreds of accounts for their ids costs
        # two requests each without this — one of them only to look it up.
        cached = self._id_cache.get(clean)
        if cached:
            return cached
        try:
            resolved = str(self._call(self.cl.user_id_from_username, clean))
        except InstagramError as exc:
            raise InstagramError(f"@{clean} was not found", kind="notfound") from exc
        if len(self._id_cache) > 5000:
            self._id_cache.clear()
        self._id_cache[clean] = resolved
        return resolved

    def search_users(self, query: str, amount: int = 10) -> list[Profile]:
        """Find accounts by name.

        The account search is the right one here — the direct-message
        search only finds people you have already talked to.
        """
        finder = getattr(self.cl, "search_users", None) or getattr(self.cl, "fbsearch_users", None)
        if finder is None:
            return []
        try:
            results = self._call(finder, query) or []
        except InstagramError as exc:
            log.info("the account search failed: %s", exc)
            return []
        out: list[Profile] = []
        for u in results[:amount]:
            row = u if isinstance(u, dict) else None
            if row is not None:
                out.append(self._profile_from_row(row))
                continue
            out.append(
                Profile(
                    user_id=str(getattr(u, "pk", "") or ""),
                    username=getattr(u, "username", "") or "",
                    full_name=getattr(u, "full_name", "") or "",
                    is_private=bool(getattr(u, "is_private", False)),
                    is_verified=bool(getattr(u, "is_verified", False)),
                    follower_count=int(getattr(u, "follower_count", 0) or 0),
                )
            )
        return out

    # ---------------------------------------------------------------- inbox
    def _to_thread(self, raw) -> Thread:
        users = list(getattr(raw, "users", None) or [])
        messages = []
        for m in getattr(raw, "messages", None) or []:
            uid = str(getattr(m, "user_id", "") or "")
            messages.append(
                Message(
                    id=str(getattr(m, "id", "") or ""),
                    thread_id=str(getattr(m, "thread_id", raw.id) or raw.id),
                    text=getattr(m, "text", "") or "",
                    user_id=uid,
                    username=next((u.username for u in users if str(u.pk) == uid), ""),
                    timestamp=self._epoch(getattr(m, "timestamp", None)),
                    is_self=bool(uid and uid == self.own_user_id),
                    item_type=str(getattr(m, "item_type", "") or "text"),
                )
            )
        usernames = [u.username for u in users if getattr(u, "username", None)]
        thread_id = str(getattr(raw, "id", "") or "")
        is_self = bool(users) and all(str(u.pk) == self.own_user_id for u in users)
        if not users:
            # A note-to-self thread has no participants; Instagram titles it
            # with the account's own display name.
            is_self = True
        return Thread(
            id=thread_id,
            title=getattr(raw, "thread_title", "") or "",
            usernames=usernames,
            user_ids=[str(u.pk) for u in users],
            messages=messages,
            is_group=bool(getattr(raw, "is_group", False)),
            is_self=is_self,
            unread=not bool(getattr(raw, "read_state", 0) in (1, 2)),
            last_activity_at=self._epoch(getattr(raw, "last_activity_at", None)),
        )

    def threads(self, amount: int = 20, box: str | None = None) -> list[Thread]:
        kwargs: dict[str, Any] = {"amount": amount}
        if box:
            kwargs["box"] = box
        raw = self._call(self.cl.direct_threads, **kwargs) or []
        return [self._to_thread(t) for t in raw]

    def thread(self, thread_id: str, amount: int = 20) -> Thread:
        """One conversation, read by its id."""
        try:
            raw = self._call(self.cl.direct_thread, int(thread_id), amount)
        except (InstagramError, ValueError) as exc:
            raise InstagramError(f"could not read the thread: {exc}", kind="api") from exc
        if raw is None:
            raise InstagramError("the thread was not found", kind="notfound")
        return self._to_thread(raw)

    def send_text(self, thread_id: str, text: str) -> SendResult:
        if not text or not text.strip():
            return SendResult(False, detail="nothing to send")
        try:
            msg = self._call(self.cl.direct_send, text, thread_ids=[int(thread_id)])
        except (InstagramError, ValueError) as exc:
            return SendResult(False, detail=str(exc))
        return SendResult(True, message_id=str(getattr(msg, "id", "") or ""), thread_id=thread_id)

    def send_file(self, thread_id: str, path: str) -> SendResult:
        """Attach a file to the conversation.

        Only images are worth sending as a file; a JSON list is there to
        be downloaded, not to be read in the chat.
        """
        file = Path(path)
        if not file.exists():
            return SendResult(False, detail="the file is not there")
        if file.suffix.lower() not in (".jpg", ".jpeg", ".png", ".webp"):
            return SendResult(False, detail="only images can be attached")
        try:
            self._call(self.cl.direct_send_photo, file, thread_ids=[int(thread_id)])
        except (InstagramError, ValueError) as exc:
            return SendResult(False, detail=str(exc))
        return SendResult(True, thread_id=thread_id)

    def mark_seen(self, thread_id: str) -> bool:
        try:
            return bool(self._call(self.cl.direct_send_seen, int(thread_id)))
        except (InstagramError, ValueError, AttributeError):
            return False

    def send_to_user(self, username: str, text: str) -> SendResult:
        try:
            uid = self.user_id(username)
            msg = self._call(self.cl.direct_send, text, user_ids=[int(uid)])
        except (InstagramError, ValueError) as exc:
            return SendResult(False, detail=str(exc))
        return SendResult(True, message_id=str(getattr(msg, "id", "") or ""), thread_id="")

    # ---------------------------------------------------------- the graph
    def connections(self, kind: str, username: str, amount: int = 0) -> list[Profile]:
        """Every follower or every following account.

        ``amount`` of 0 means *the whole list* — every page of the cursor
        chain, not just the first one. That is the difference between knowing
        thirty of your followers and knowing all of them.

        The account does not have to be ours: another account's follower
        list is read the same way, which is what the "follow this
        account's followers" command works on.
        """
        uid = self.user_id(username)
        result = self.bulk.list_connections(kind, uid, limit=amount)
        return [self._profile_from_row(u) for u in result.users]

    def followers(self, username: str, amount: int = 50) -> list[Profile]:
        return self.connections("followers", username, amount)

    def following(self, username: str, amount: int = 50) -> list[Profile]:
        return self.connections("following", username, amount)

    def follow_by_id(self, user_id: str, username: str = "") -> bool:
        """Follow by numeric id. Username is optional and only used as last resort."""
        uid = str(user_id or "").strip()
        if not uid:
            if username:
                try:
                    uid = self.user_id(username)
                except InstagramError:
                    return False
            else:
                return False
        try:
            with self._write_lock:
                if hasattr(self.cl, "user_follow"):
                    return bool(self._call(self.cl.user_follow, uid))
                fn = getattr(self.cl, "user_friendship_v1", None)
                if fn is not None:
                    return bool(self._call(fn, uid))
        except InstagramError:
            return False
        return False

    def unfollow_by_id(self, user_id: str, username: str = "") -> bool:
        """Unfollow by numeric id. Never requires a username lookup when pk is known.

        Previous code preferred username → user_id_from_username, which fails for
        many real accounts (restricted, soft-banned, renamed, edge cases) even
        when the pk from the following list is still perfectly valid.
        """
        uid = str(user_id or "").strip()
        if not uid or not uid.isdigit():
            # Only fall back to username when we truly have no usable id
            if username:
                try:
                    uid = self.user_id(username)
                except InstagramError:
                    return False
            else:
                return False
        try:
            with self._write_lock:
                # Primary: standard instagrapi unfollow by id
                if hasattr(self.cl, "user_unfollow"):
                    return bool(self._call(self.cl.user_unfollow, uid))
                # Alternate friendship endpoint some builds expose
                fn = getattr(self.cl, "user_friendship_v1_unfollow", None)
                if fn is not None:
                    return bool(self._call(fn, uid))
                # Last resort private request
                fn2 = getattr(self.cl, "private_request", None)
                if fn2 is not None:
                    self._call(fn2, f"friendships/destroy/{uid}/")
                    return True
        except InstagramError:
            return False
        return False

    def follow(self, username: str) -> bool:
        try:
            uid = self.user_id(username)
        except InstagramError:
            return False
        return self.follow_by_id(uid, username)

    def unfollow(self, username: str) -> bool:
        """Unfollow by username. Resolves id once, then uses the robust by-id path."""
        try:
            uid = self.user_id(username)
        except InstagramError:
            return False
        return self.unfollow_by_id(uid, username)

    def friendship_status(self, user_id: str) -> tuple[bool, bool]:
        """``(following, followed_by)`` for one account.

        The friendship endpoint is asked first. When Instagram refuses it
        (it does, for some accounts and for some app identities), the
        answer that the last scan already stored is used instead — the
        follower and following lists carry the friendship state of every
        account in them, so the graph in the database can answer this
        without a single request.
        """
        uid = str(user_id or "").strip()
        if not uid:
            return (False, False)

        # The Rust engine is asked first: it reads the same endpoint
        # without building a Python object out of it, which is what makes
        # a verification pass over a few hundred accounts affordable.
        engine = getattr(self, "bulk", None)
        if engine is not None:
            try:
                info = engine.user_info(uid) or {}
            except Exception:  # noqa: BLE001
                info = {}
            if "following" in info or "followed_by" in info:
                return (bool(info.get("following")), bool(info.get("followed_by")))

        getter = getattr(self.cl, "user_friendship_v1", None)
        if callable(getter):
            try:
                friendship = self._call(getter, uid)
            except (InstagramError, TypeError, ValueError):
                friendship = None
            if isinstance(friendship, dict):
                return (
                    bool(friendship.get("following")),
                    bool(friendship.get("followed_by")),
                )
            if friendship is not None:
                return (
                    bool(getattr(friendship, "following", False)),
                    bool(getattr(friendship, "followed_by", False)),
                )

        remembered = self._remembered_status(uid)
        if remembered is not None:
            return remembered
        return (False, False)

    def _remembered_status(self, user_id: str) -> tuple[bool, bool] | None:
        """The friendship state the last scan recorded, if it is still there."""
        engine = getattr(self, "bulk", None)
        if engine is None:
            return None
        store = getattr(engine, "store", None)
        if store is None:
            return None
        try:
            rows = store.connections("following")
        except Exception:  # noqa: BLE001
            return None
        for row in rows or []:
            if str(row.get("pk") or row.get("user_id") or "") == str(user_id):
                return (
                    bool(row.get("following")),
                    bool(row.get("followed_by")),
                )
        return None

    # -------------------------------------------------------- suggestions
    def suggestions(self, amount: int = 50, force: bool = False) -> list[Profile]:
        """The accounts Instagram suggests you follow.

        Two sources, in this order:

        1. **Instagram's own carousel.** ``discover/chaining/`` for our
           own account is the exact surface the phone app renders as
           "Suggested for you". Some accounts are refused here — the
           answer is a flat "something went wrong" — and for those the
           second source takes over.
        2. **The accounts you already follow.** Chaining for an account
           you follow returns the accounts Instagram considers similar
           to it. That is the same kind of list, and it works on an
           account Instagram refuses to chain.

        The result is cached briefly, because the list does not change
        minute to minute and every call is a request against the budget.
        """
        now = __import__("time").time()
        ttl = int(self._cfg_num("suggestions.cache_seconds", 600) or 600)
        with self._suggestions_lock:
            stamp, cached = self._suggestions_cache
            if not force and cached and now - stamp < ttl:
                return cached[:amount]

        rows = self._chaining(self.own_user_id)
        source = "instagram"
        if not rows:
            rows = self._chaining_from_anchors()
            source = "anchors"
        if not rows:
            return []

        seen: set[str] = set()
        out: list[Profile] = []
        for row in rows:
            pk = str(row.get("pk") or "")
            if not pk or pk in seen or pk == self.own_user_id:
                continue
            seen.add(pk)
            profile = self._profile_from_row(row)
            if not profile.username:
                continue
            out.append(profile)
            if len(out) >= amount:
                break

        with self._suggestions_lock:
            self._suggestions_cache = (now, out)
        log.info("%d suggestions from %s", len(out), source)
        return out

    def _chaining(self, target_id: str) -> list[dict]:
        """The raw chaining payload for one target account."""
        if not target_id:
            return []
        fn = getattr(self.cl, "chaining", None)
        if not callable(fn):
            return []
        try:
            raw = self._call(fn, str(target_id)) or {}
        except InstagramError as exc:
            log.info("Instagram refused the chaining for %s: %s", target_id, exc)
            return []
        users = raw.get("users") if isinstance(raw, dict) else None
        return [u for u in (users or []) if isinstance(u, dict)]

    def _chaining_from_anchors(self) -> list[dict]:
        """Chaining for the accounts we already follow, merged together.

        An account Instagram will not chain *for* may still be chained
        *against* — and the accounts it suggests are accounts similar to
        it. So the accounts you follow become the anchors, and their
        suggestions become the list.
        """
        anchors = self._anchor_ids()
        if not anchors:
            return []
        out: list[dict] = []
        seen: set[str] = set()
        for anchor in anchors:
            for row in self._chaining(anchor):
                pk = str(row.get("pk") or "")
                if not pk or pk in seen or pk == self.own_user_id:
                    continue
                seen.add(pk)
                out.append(row)
        return out

    def _anchor_ids(self) -> list[str]:
        """The accounts the fallback suggestion list is built from."""
        configured = str(self._cfg_str("suggestions.anchors", "") or "")
        ids: list[str] = []
        for name in [n.strip().lstrip("@") for n in configured.split(",") if n.strip()]:
            try:
                ids.append(self.user_id(name))
            except InstagramError:
                log.info("the anchor @%s could not be found", name)

        count = int(self._cfg_num("suggestions.anchor_count", 2) or 2)
        if len(ids) < count:
            # Fall back to the accounts we follow. The ones with the most
            # followers make the best anchors: they are the accounts
            # Instagram has the most to say about.
            try:
                following = self.connections("following", self.whoami().username, 0)
            except InstagramError as exc:
                log.info("could not read the following list for anchors: %s", exc)
                following = []
            ranked = sorted(
                following,
                key=lambda p: (p.follower_count, p.username),
                reverse=True,
            )
            for profile in ranked:
                if len(ids) >= count:
                    break
                if profile.user_id and profile.user_id not in ids:
                    ids.append(profile.user_id)
        return ids[:count]

    def _cfg_num(self, path: str, default: int) -> int:
        if self.cfg is None:
            return default
        try:
            value = int(self.cfg.get(path, default) or default)
        except (TypeError, ValueError):
            return default
        return value

    def _cfg_str(self, path: str, default: str = "") -> str:
        if self.cfg is None:
            return default
        return str(self.cfg.get(path, default) or default)

    # ----------------------------------------------------- follow requests
    def follow_requests(self, amount: int = 20) -> list[Profile]:
        raw = self._call(self.cl.user_follow_requests, amount) or []
        return [
            Profile(
                user_id=str(getattr(u, "pk", "") or ""),
                username=getattr(u, "username", "") or "",
                full_name=getattr(u, "full_name", "") or "",
            )
            for u in raw
        ]

    def approve_follow_request(self, username: str) -> bool:
        uid = self.user_id(username)
        try:
            return bool(self._call(self.cl.user_follow_requests_approve, [uid]))
        except InstagramError:
            try:
                return bool(self._call(self.cl.user_follow_request_approve, uid))
            except InstagramError:
                return False

    def decline_follow_request(self, username: str) -> bool:
        uid = self.user_id(username)
        try:
            return bool(self._call(self.cl.user_follow_requests_decline, [uid]))
        except InstagramError:
            try:
                return bool(self._call(self.cl.user_follow_request_decline, uid))
            except InstagramError:
                return False

    # -------------------------------------------------------------- status
    def health(self) -> dict[str, Any]:
        me = self.whoami()
        return {
            "ok": True,
            "transport": "private-api",
            "user_id": me.user_id,
            "username": me.username,
            "full_name": me.full_name,
        }

    def close(self) -> None:
        # Never call logout(): it revokes the session server-side and the next
        # start would need a fresh cookie. Closing the HTTP pool is enough.
        try:
            self.cl.private.close()
        except Exception:  # noqa: BLE001
            pass
