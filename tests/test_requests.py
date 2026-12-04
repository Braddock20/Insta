"""The request desk — accepting message requests by itself.

Instagram puts every message from somebody you do not follow into the
message-requests box, and that is where collaboration invites arrive.
The desk watches that box and accepts what should be accepted.
"""

from __future__ import annotations

import pytest

from ibot.client.fake import FakeClient
from ibot.requests import RequestDesk


@pytest.fixture()
def desk_client():
    """A client with an empty inbox — the shared one already has a request."""
    return FakeClient(own_user_id="1", own_username="me")


def _desk(client, cfg, store, **over):
    cfg.set("requests.auto_accept", True)
    # No waiting in the tests.
    cfg.set("requests.gap_min", 0)
    cfg.set("requests.gap_max", 0)
    for key, value in over.items():
        cfg.set(f"requests.{key}", value)
    return RequestDesk(client, cfg, store)


def test_a_message_request_is_accepted(desk_client, cfg, store):
    desk_client.add_thread("r1", "alice", ["hey, let's make a collab video"], pending=True)
    desk = _desk(desk_client, cfg, store)

    result = desk.check_once()

    assert result.seen == 1
    assert result.accepted == 1
    assert "r1" in desk_client.approved
    # The acceptance is written down.
    assert store.request_accepted("r1")


def test_the_same_request_is_never_accepted_twice(desk_client, cfg, store):
    desk_client.add_thread("r1", "alice", ["hello"], pending=True)
    desk = _desk(desk_client, cfg, store)

    desk.check_once()
    desk_client.approved.clear()
    # Instagram keeps offering the same request for a while.
    desk_client._threads["r1"].pending = True
    second = desk.check_once()

    assert second.accepted == 0
    assert second.skipped == 1
    assert not desk_client.approved


def test_only_collaboration_requests_are_accepted_when_asked(desk_client, cfg, store):
    desk_client.add_thread("r1", "alice", ["can we work together on a campaign?"], pending=True)
    desk_client.add_thread("r2", "bob", ["nice pictures"], pending=True)
    desk = _desk(desk_client, cfg, store, only_collab=True)

    result = desk.check_once()

    assert result.accepted == 1
    assert "r1" in desk_client.approved
    assert "r2" not in desk_client.approved


def test_the_block_list_is_never_accepted(desk_client, cfg, store):
    desk_client.add_thread("r1", "spammer", ["buy my thing"], pending=True)
    desk = _desk(desk_client, cfg, store, block_list="spammer")

    result = desk.check_once()

    assert result.accepted == 0
    assert result.skipped == 1
    assert not desk_client.approved


def test_only_people_you_follow_are_accepted_when_asked(desk_client, cfg, store):
    desk_client.add_thread("r1", "alice", ["hi"], pending=True)
    desk_client.add_thread("r2", "bob", ["hi"], pending=True)
    desk_client.set_graph(followers=["alice"], following=["alice"])
    # The graph says you follow alice and nobody else.
    store.replace_connections("following", [{"pk": "1", "username": "alice"}])
    desk = _desk(desk_client, cfg, store, following_only=True)

    result = desk.check_once()

    assert result.accepted == 1
    assert "r1" in desk_client.approved
    assert "r2" not in desk_client.approved


def test_the_hourly_limit_stops_the_desk(desk_client, cfg, store):
    for i in range(4):
        desk_client.add_thread(f"r{i}", f"user{i}", ["hello"], pending=True)
    desk = _desk(desk_client, cfg, store, max_per_hour=2)

    result = desk.check_once()

    assert result.accepted == 2
    assert len(desk_client.approved) == 2


def test_the_desk_does_nothing_when_it_is_switched_off(desk_client, cfg, store):
    desk_client.add_thread("r1", "alice", ["hello"], pending=True)
    cfg.set("requests.auto_accept", False)
    desk = RequestDesk(desk_client, cfg, store)

    result = desk.check_once()

    assert result.accepted == 0
    assert not desk_client.approved


def test_the_owner_is_told_about_an_acceptance(desk_client, cfg, store):
    desk_client.add_thread("r1", "alice", ["let's collab"], pending=True)
    told: list[str] = []
    desk = _desk(desk_client, cfg, store)
    desk.notify = lambda thread_id, text: told.append(text)
    desk.owner_thread_id = "me-thread"

    desk.check_once()

    assert told
    assert "alice" in told[0]


def test_the_acceptance_is_written_to_the_audit_trail(desk_client, cfg, store):
    desk_client.add_thread("r1", "alice", ["collab please"], pending=True)
    desk = _desk(desk_client, cfg, store)

    desk.check_once()

    actions = store.recent_actions("request_accept")
    assert actions
    assert actions[0]["target"] == "alice"


def test_the_desk_finds_the_note_to_self_conversation(desk_client, cfg, store):
    desk_client.add_thread("me-thread", "me", ["/help"], self_thread=True)
    desk = _desk(desk_client, cfg, store)

    assert desk.owner() == "me-thread"
