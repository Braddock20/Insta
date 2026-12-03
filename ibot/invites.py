"""Telling a collaboration invitation apart from an ordinary message.

Instagram publishes no endpoint that lists "the collaboration invitations of
this account" on the private API, so the bot finds them the way a person
does: it reads the inbox and recognises the invitation.

The wording has changed over the years and the app is not consistent
between accounts, so the test is deliberately generous — a message that
mentions collaborating and an invitation is an invitation. The patterns
live here, in one place, so a new sentence is one line to fix.
"""

from __future__ import annotations

import hashlib
import re

# The sentences Instagram uses for an invitation. Several spellings of the
# same idea are listed because the app rewrites them from time to time.
INVITE_PATTERNS: tuple[str, ...] = (
    "invited you to collaborate",
    "invite you to collaborate",
    "inviting you to collaborate",
    "invited you to be a collaborator",
    "invite you as a collaborator",
    "add you as a collaborator",
    "added you as a collaborator",
    "become a collaborator",
    "collaboration invite",
    "collaborator invite",
    "collaborate on a post",
    "collaborate on this post",
    "collaborate on our post",
    "collaborate on a reel",
    "wants to collaborate with you",
    "want to collaborate with you",
    "asked you to collaborate",
    "invite to collaborate",
)

# The item types the app uses for the invitation card itself.
INVITE_ITEM_TYPES: tuple[str, ...] = ("collab", "invite", "collaboration")

_MEDIA_RE = re.compile(
    r"instagram\.com/(?:p|reel|tv|reels)/([A-Za-z0-9_-]+)"
    r"|(?:media_id|media_pk|invite_id)[=/](\d+)",
    re.IGNORECASE,
)


def looks_like_invite(text: str, item_type: str = "", extra_patterns=()) -> bool:
    """Is this message a collaboration invitation?"""
    kind = (item_type or "").strip().lower()
    if any(token in kind for token in INVITE_ITEM_TYPES):
        return True

    body = " ".join((text or "").lower().split())
    if not body:
        return False

    for pattern in tuple(INVITE_PATTERNS) + tuple(extra_patterns or ()):
        needle = " ".join(str(pattern).strip().lower().split())
        if needle and needle in body:
            return True
    return False


def extract_media_id(text: str) -> str:
    """The post an invitation points at, when the message carries a link."""
    match = _MEDIA_RE.search(text or "")
    if not match:
        return ""
    return match.group(2) or match.group(1) or ""


def invite_key(username: str, media_id: str, thread_id: str, text: str) -> str:
    """A stable identity for an invitation, so it is never handled twice.

    The hash is not Python's built-in hash() — that is salted per process,
    so the same invitation would get a different key after every restart
    and the bot would answer it again and again.
    """
    if media_id:
        return f"media:{media_id}"
    raw = f"{username}|{thread_id}|{(text or '')[:120]}"
    return "dm:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
