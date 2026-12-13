"""Shared fixtures.

Every test runs against the in-memory fake client, so the suite needs no
account, no network and no browser. That is what makes it possible to run
the tests on a free Render instance or in CI in a couple of seconds.
"""

from __future__ import annotations

import pytest

from ibot.client.fake import FakeClient
from ibot.commands import CommandRouter
from ibot.config import load
from ibot.guardrails import Guardrails
from ibot.store import Store


@pytest.fixture()
def cfg(tmp_path):
    """A config rooted in a temp folder."""
    config = load(tmp_path)
    config.set("behaviour.reply_delay_min", 0)
    config.set("behaviour.reply_delay_max", 0)
    config.set("behaviour.baseline_only", False)
    config.set("behaviour.cooldown_seconds", 0)
    config.set("behaviour.hourly_cap", 0)
    config.set("behaviour.daily_cap", 0)
    config.set("behaviour.global_daily_cap", 0)
    config.set("unfollow.gap_min", 0)
    config.set("unfollow.gap_max", 0)
    config.set("follow.gap_min", 0)
    config.set("follow.gap_max", 0)
    return config


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "state" / "igbot.db")
    yield s
    s.close()


@pytest.fixture()
def guardrails(store, cfg):
    return Guardrails(store, cfg)


@pytest.fixture()
def client():
    """A fake Instagram with a graph: alice and bob follow you, you follow
    alice, carol and dave — so carol and dave do not follow back."""
    c = FakeClient(own_user_id="1", own_username="me")
    c.add_profile("alice", user_id="101")
    c.add_profile("bob", user_id="102")
    c.add_profile("carol", user_id="103")
    c.add_profile("dave", user_id="104")
    c.add_profile("erin", user_id="105")
    c.set_graph(
        followers=["alice", "bob", "erin"],
        following=["alice", "carol", "dave"],
    )
    c.add_thread("t1", "me", ["/help"], self_thread=True)
    return c


@pytest.fixture()
def router(client, cfg, store, guardrails):
    return CommandRouter(
        client,
        cfg,
        store=store,
        guardrails=guardrails,
    )
