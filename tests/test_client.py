"""The client contract."""

from __future__ import annotations

import pytest

from ibot.client.base import BaseClient, Profile
from ibot.client.fake import FakeClient


def test_the_contract_is_follow_and_unfollow_only():
    """Every method of the contract is about the follow graph (or the
    conversation the commands come in through)."""
    allowed = {
        "whoami", "profile", "user_id", "search_users",
        "threads", "thread", "send_text", "send_to_user", "send_file", "mark_seen",
        "connections", "followers", "following",
        "follow", "unfollow", "follow_by_id", "unfollow_by_id", "friendship_status",
        "suggestions", "follow_requests", "approve_follow_request",
        "decline_follow_request", "health", "close",
    }
    public = {
        name
        for name in dir(BaseClient)
        if not name.startswith("_")
        and callable(getattr(BaseClient, name))
    }
    assert public - allowed == set()


def test_the_fake_keeps_a_graph():
    client = FakeClient(own_user_id="1", own_username="me")
    client.set_graph(followers=["alice"], following=["bob"])
    assert [p.username for p in client.followers("me", 0)] == ["alice"]
    assert [p.username for p in client.following("me", 0)] == ["bob"]
    assert client.friendship_status(client.user_id("alice")) == (False, True)
    assert client.friendship_status(client.user_id("bob")) == (True, False)


def test_the_fake_follows_and_unfollows():
    client = FakeClient(own_user_id="1", own_username="me")
    client.set_graph(followers=[], following=[])
    client.add_profile("alice", user_id="101")
    assert client.follow("alice")
    assert "alice" in client.followed
    assert client.unfollow_by_id("101")
    assert "alice" in client.unfollowed


def test_a_profile_knows_its_handle():
    assert Profile(user_id="1", username="me").handle == "@me"
