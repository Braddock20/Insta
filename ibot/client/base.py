"""The client contract — following and unfollowing, nothing else.

The bot has exactly one job now: keep the follow graph in the shape the
account owner wants it. Everything that is not about who follows whom was
taken out, and this file is the proof of it: if a method is not here, the
bot cannot do it, whatever the transport underneath happens to support.

Two implementations exist:

* :class:`ibot.client.ig.ApiClient` — talks to Instagram's own mobile API
  over plain HTTP. No browser, no Chromium, ~60 MB of RAM.
* :class:`ibot.client.fake.FakeClient` — an in-memory fake used by the tests.

Keeping the bot written against this contract is what makes the whole thing
testable without an account.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Profile:
    """An Instagram account."""

    user_id: str
    username: str
    full_name: str = ""
    is_private: bool = False
    is_verified: bool = False
    follower_count: int = 0
    following_count: int = 0
    media_count: int = 0
    biography: str = ""

    @property
    def handle(self) -> str:
        return f"@{self.username}"


@dataclass
class Message:
    """One direct message."""

    id: str
    thread_id: str
    text: str
    user_id: str
    username: str
    timestamp: float = 0.0
    is_self: bool = False
    item_type: str = "text"

    @property
    def is_command(self) -> bool:
        """True when the message looks like a bot command."""
        return self.text.strip().startswith("/")


@dataclass
class Thread:
    """A direct conversation."""

    id: str
    title: str = ""
    usernames: list[str] = field(default_factory=list)
    user_ids: list[str] = field(default_factory=list)
    messages: list[Message] = field(default_factory=list)
    is_group: bool = False
    is_self: bool = False
    unread: bool = False
    pending: bool = False
    last_activity_at: float = 0.0

    def other_users(self, own_user_id: str) -> list[str]:
        """Usernames in the thread that are not us."""
        return [u for u in self.usernames if u != own_user_id]

    @property
    def peer(self) -> str:
        """Best-effort name of the person on the other side."""
        others = self.other_users("")
        return others[0] if others else self.title


@dataclass
class SendResult:
    """Outcome of a send attempt."""

    ok: bool
    message_id: str = ""
    detail: str = ""
    thread_id: str = ""


class BaseClient:
    """The operations the bot needs from Instagram.

    Subclasses raise :class:`NotImplementedError` for anything they do not
    support, so a partial backend fails loudly instead of silently doing
    nothing.
    """

    name = "base"

    # ------------------------------------------------------------- account
    def whoami(self) -> Profile:
        raise NotImplementedError

    def profile(self, username: str) -> Profile:
        raise NotImplementedError

    def user_id(self, username: str) -> str:
        raise NotImplementedError

    def search_users(self, query: str, amount: int = 10) -> list[Profile]:
        raise NotImplementedError

    # ---------------------------------------------------------------- inbox
    def threads(self, amount: int = 20, box: str | None = None) -> list[Thread]:
        raise NotImplementedError

    def thread(self, thread_id: str, amount: int = 20) -> Thread:
        """One conversation, read by its id.

        The bot reads the same conversation over and over, so knowing its
        id turns twenty requests a poll into one.
        """
        raise NotImplementedError

    def send_text(self, thread_id: str, text: str) -> SendResult:
        raise NotImplementedError

    def send_to_user(self, username: str, text: str) -> SendResult:
        raise NotImplementedError

    def send_file(self, thread_id: str, path: str) -> SendResult:
        raise NotImplementedError

    def mark_seen(self, thread_id: str) -> bool:
        raise NotImplementedError

    # ---------------------------------------------------------- the graph
    def connections(self, kind: str, username: str, amount: int = 0) -> list[Profile]:
        """Every follower or every following account.

        ``amount`` of 0 means the whole list — every page of the cursor
        chain, not just the first one.
        """
        raise NotImplementedError

    def followers(self, username: str, amount: int = 50) -> list[Profile]:
        raise NotImplementedError

    def following(self, username: str, amount: int = 50) -> list[Profile]:
        raise NotImplementedError

    def follow(self, username: str) -> bool:
        raise NotImplementedError

    def unfollow(self, username: str) -> bool:
        raise NotImplementedError

    def follow_by_id(self, user_id: str, username: str = "") -> bool:
        """Follow by numeric id. Username is optional fallback only."""
        raise NotImplementedError

    def unfollow_by_id(self, user_id: str, username: str = "") -> bool:
        """Unfollow by numeric id. Prefer pk; username only used if pk missing."""
        raise NotImplementedError

    def friendship_status(self, user_id: str) -> tuple[bool, bool]:
        """``(following, followed_by)`` for one account.

        This is the check that keeps a cleanup honest: right before
        removing somebody, the bot asks Instagram whether that person
        is still following back. A list that was taken an hour ago can
        be out of date, and an account that followed back in the
        meantime must not be removed.
        """
        raise NotImplementedError

    def suggestions(self, amount: int = 50) -> list[Profile]:
        """The accounts Instagram itself suggests you follow.

        This is the ``People you may know`` panel of the phone app. It is
        the one list of follow targets that Instagram hands over without
        being asked, so it is also the safest one to automate.
        """
        raise NotImplementedError

    # ----------------------------------------------------- follow requests
    def follow_requests(self, amount: int = 20) -> list[Profile]:
        raise NotImplementedError

    def approve_follow_request(self, username: str) -> bool:
        raise NotImplementedError

    def decline_follow_request(self, username: str) -> bool:
        raise NotImplementedError

    # -------------------------------------------------------------- status
    def health(self) -> dict[str, Any]:
        raise NotImplementedError

    def close(self) -> None:
        return None

    # ------------------------------------------------------------- helpers
    @staticmethod
    def _epoch(value: Any) -> float:
        """Convert an Instagram timestamp to epoch seconds.

        Instagram returns either a POSIX timestamp or a timezone-aware
        datetime depending on the endpoint, so both are handled here.
        """
        if value is None:
            return 0.0
        if isinstance(value, (int, float)):
            return float(value)
        try:
            return value.timestamp()
        except AttributeError:
            return time.time()
