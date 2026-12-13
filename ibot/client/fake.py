"""An in-memory fake Instagram.

The tests run against this, which means the whole bot — the inbox poll,
the guardrails, the command router and the graph logic — is exercised
without a network connection and without an account. That is the difference
between a suite that runs in a second on a Render free tier and one that
needs a live login.

The fake keeps a real graph: who follows whom. The commands work on that
graph, so a test can set up "you follow alice, bob and carol; only alice
follows you back" and check that the cleanup removes exactly bob and carol.
"""

from __future__ import annotations

import itertools
import time
from typing import Any

from .base import (
    BaseClient,
    Message,
    Profile,
    SendResult,
    Thread,
)


class FakeClient(BaseClient):
    """A tiny, deterministic Instagram."""

    name = "fake"

    def __init__(self, own_user_id: str = "1", own_username: str = "me"):
        self.own_user_id = own_user_id
        self.own_username = own_username
        self._ids = itertools.count(1000)
        self._threads: dict[str, Thread] = {}
        self._profiles: dict[str, Profile] = {
            own_username: Profile(
                user_id=own_user_id,
                username=own_username,
                full_name="Me",
                follower_count=10,
                following_count=5,
                media_count=2,
            )
        }
        self._following: set[str] = set()
        self._graph: bool | None = None
        self._graph_followers: set[str] = set()
        self._graph_following: set[str] = set()
        # The graphs of other accounts: username -> [followers, following].
        self._user_graphs: dict[str, list[set[str]]] = {}
        self._suggestions: list[str] = []
        self._requests: set[str] = set()
        self.sent: list[tuple[str, str]] = []
        self.followed: list[str] = []
        self.unfollowed: list[str] = []
        self.approved: list[str] = []
        self.declined: list[str] = []
        # Set to a number to make the next calls fail — used to test the
        # error paths.
        self.fail_after: int | None = None
        self.calls = 0

    # ------------------------------------------------------------- helpers
    def _next_id(self) -> str:
        return str(next(self._ids))

    def _maybe_fail(self):
        self.calls += 1
        if self.fail_after is not None and self.calls > self.fail_after:
            raise RuntimeError("the fake client was told to fail")

    def add_profile(self, username: str, **kwargs) -> Profile:
        """Register an account the fake knows about."""
        profile = Profile(
            user_id=str(kwargs.pop("user_id", abs(hash(username)) % 100000)),
            username=username,
            full_name=kwargs.pop("full_name", username),
            **kwargs,
        )
        self._profiles[username] = profile
        return profile

    def add_thread(
        self,
        thread_id: str,
        username: str,
        texts: list[str],
        user_id: str | None = None,
        pending: bool = False,
        self_thread: bool = False,
    ) -> Thread:
        """Create a thread with messages from ``username``."""
        uid = user_id or (self.own_user_id if self_thread else str(hash(username) % 100000))
        thread = Thread(
            id=thread_id,
            title=username,
            usernames=[] if self_thread else [username],
            user_ids=[] if self_thread else [uid],
            is_self=self_thread,
            pending=pending,
            unread=True,
        )
        for text in texts:
            thread.messages.append(
                Message(
                    id=self._next_id(),
                    thread_id=thread_id,
                    text=text,
                    user_id=uid,
                    username=self.own_username if self_thread else username,
                    timestamp=time.time(),
                    is_self=self_thread,
                )
            )
        self._threads[thread_id] = thread
        self._profiles.setdefault(
            username,
            Profile(user_id=uid, username=username, full_name=username),
        )
        return thread

    def add_message(self, thread_id: str, text: str, is_self: bool = False, username: str = ""):
        thread = self._threads[thread_id]
        uid = self.own_user_id if is_self else (thread.user_ids[0] if thread.user_ids else "2")
        msg = Message(
            id=self._next_id(),
            thread_id=thread_id,
            text=text,
            user_id=uid,
            username=self.own_username if is_self else (username or thread.usernames[:1] or [""])[0],
            timestamp=time.time(),
            is_self=is_self,
        )
        thread.messages.append(msg)
        return msg

    # ------------------------------------------------------------- account
    def whoami(self) -> Profile:
        return self._profiles[self.own_username]

    def profile(self, username: str) -> Profile:
        name = (username or "").lstrip("@")
        if name not in self._profiles:
            raise KeyError(name)
        return self._profiles[name]

    def user_id(self, username: str) -> str:
        return self.profile(username).user_id

    def search_users(self, query: str, amount: int = 10) -> list[Profile]:
        needle = (query or "").lower().lstrip("@")
        hits = [
            p
            for name, p in self._profiles.items()
            if needle in name.lower() or needle in p.full_name.lower()
        ]
        return hits[:amount]

    # --------------------------------------------------------------- inbox
    def threads(self, amount: int = 20, box: str | None = None) -> list[Thread]:
        return list(self._threads.values())[:amount]

    def thread(self, thread_id: str, amount: int = 20) -> Thread:
        return self._threads[thread_id]

    def send_text(self, thread_id: str, text: str) -> SendResult:
        self._maybe_fail()
        self.sent.append((thread_id, text))
        return SendResult(True, message_id=self._next_id(), thread_id=thread_id)

    def send_file(self, thread_id: str, path: str) -> SendResult:
        self.sent.append((thread_id, f"file:{path}"))
        return SendResult(True, thread_id=thread_id)

    def mark_seen(self, thread_id: str) -> bool:
        return True

    def send_to_user(self, username: str, text: str) -> SendResult:
        self._maybe_fail()
        self.sent.append((username, text))
        return SendResult(True, message_id=self._next_id())

    # ---------------------------------------------------------- the graph
    def followers(self, username: str, amount: int = 50) -> list[Profile]:
        return self.connections("followers", username, amount)

    def following(self, username: str, amount: int = 50) -> list[Profile]:
        return self.connections("following", username, amount)

    def connections(self, kind: str, username: str, amount: int = 0) -> list[Profile]:
        """The whole follower/following list — every page of it.

        ``amount`` of 0 means all of them.
        """
        name = (username or "").lstrip("@")
        if name and name != self.own_username and name in self._user_graphs:
            entry = self._user_graphs[name]
            names = entry[0] if kind == "followers" else entry[1]
            people = [self._profiles[n] for n in sorted(names) if n in self._profiles]
            return people[:amount] if amount else people
        if self._graph is not None:
            names = self._graph_followers if kind == "followers" else self._graph_following
            people = [self._profiles[n] for n in sorted(names) if n in self._profiles]
        else:
            people = list(self._profiles.values())
        return people[:amount] if amount else people

    def set_graph(self, followers: list[str], following: list[str]) -> None:
        """Put a follower graph in place — used by the tests."""
        self._graph = True
        self._graph_followers = set(followers)
        self._graph_following = set(following)
        for name in list(self._graph_followers) + list(self._graph_following):
            self._profiles.setdefault(
                name,
                Profile(user_id=str(abs(hash(name)) % 100000), username=name, full_name=name),
            )

    def set_user_graph(
        self,
        username: str,
        followers: list[str] | None = None,
        following: list[str] | None = None,
    ) -> None:
        """The graph of another account — used by the steal tests."""
        entry = self._user_graphs.setdefault(username, [set(), set()])
        if followers is not None:
            entry[0] = set(followers)
        if following is not None:
            entry[1] = set(following)
        for name in entry[0] | entry[1]:
            self._profiles.setdefault(
                name,
                Profile(user_id=str(abs(hash(name)) % 100000), username=name, full_name=name),
            )

    def set_suggestions(self, usernames: list[str]) -> None:
        """The accounts Instagram suggests, for the tests."""
        self._suggestions = list(usernames)
        for name in usernames:
            self._profiles.setdefault(
                name,
                Profile(user_id=str(abs(hash(name)) % 100000), username=name, full_name=name),
            )

    def follow(self, username: str) -> bool:
        self._maybe_fail()
        self.followed.append(username)
        self._following.add(username)
        return True

    def unfollow(self, username: str) -> bool:
        self._maybe_fail()
        self.unfollowed.append(username)
        self._following.discard(username)
        return True

    def _name_of(self, user_id: str, username: str = "") -> str:
        """The name of an account, when only the id is known."""
        if username:
            return username
        for name, profile in self._profiles.items():
            if str(profile.user_id) == str(user_id):
                return name
        return str(user_id)

    def follow_by_id(self, user_id: str, username: str = "") -> bool:
        self._maybe_fail()
        name = self._name_of(user_id, username)
        self.followed.append(name)
        self._following.add(name)
        return True

    def unfollow_by_id(self, user_id: str, username: str = "") -> bool:
        self._maybe_fail()
        name = self._name_of(user_id, username)
        self.unfollowed.append(name)
        self._following.discard(name)
        return True

    def friendship_status(self, user_id: str) -> tuple[bool, bool]:
        """``(following, followed_by)`` taken from the fake graph."""
        name = ""
        for username, profile in self._profiles.items():
            if str(profile.user_id) == str(user_id):
                name = username
                break
        if not name:
            return (False, False)
        following = name in self._graph_following
        followed_by = name in self._graph_followers
        return (following, followed_by)

    # -------------------------------------------------------- suggestions
    def suggestions(self, amount: int = 50, force: bool = False) -> list[Profile]:
        out: list[Profile] = []
        for name in self._suggestions:
            profile = self._profiles.get(name)
            if profile is not None:
                out.append(profile)
            if len(out) >= amount:
                break
        return out

    # ----------------------------------------------------- follow requests
    def follow_requests(self, amount: int = 20) -> list[Profile]:
        return [
            self._profiles[name]
            for name in sorted(self._requests)
            if name in self._profiles
        ][:amount]

    def add_follow_request(self, username: str) -> None:
        self._requests.add(username)
        self._profiles.setdefault(
            username,
            Profile(user_id=str(abs(hash(username)) % 100000), username=username, full_name=username),
        )

    def approve_follow_request(self, username: str) -> bool:
        self.approved.append(username)
        self._requests.discard(username)
        return True

    def decline_follow_request(self, username: str) -> bool:
        self.declined.append(username)
        self._requests.discard(username)
        return True

    # -------------------------------------------------------------- status
    def health(self) -> dict[str, Any]:
        return {
            "ok": True,
            "transport": "fake",
            "user_id": self.own_user_id,
            "username": self.own_username,
        }
