"""The command loop: commands run, and they never run twice."""

from __future__ import annotations

from ibot.dm import DMBot, fingerprint_for
from ibot.client.fake import FakeClient
from ibot.config import load
from ibot.guardrails import Guardrails
from ibot.store import Store


def _bot(tmp_path, client, cfg=None):
    cfg = cfg or load(tmp_path)
    cfg.set("behaviour.reply_delay_min", 0)
    cfg.set("behaviour.reply_delay_max", 0)
    store = Store(tmp_path / "state" / "igbot.db")
    guardrails = Guardrails(store, cfg)
    from ibot.commands import CommandRouter

    router = CommandRouter(client, cfg, store=store, guardrails=guardrails)
    bot = DMBot(client, cfg, store, guardrails, command_router=router)
    return bot, store


def test_the_note_to_self_thread_is_found(tmp_path):
    client = FakeClient(own_user_id="1", own_username="me")
    client.add_thread("t1", "me", ["/help"], self_thread=True)
    bot, store = _bot(tmp_path, client)
    thread = bot._self_thread()
    assert thread is not None
    assert thread.id == "t1"
    store.close()


def test_a_command_is_run_and_answered(tmp_path):
    client = FakeClient(own_user_id="1", own_username="me")
    client.add_thread("t1", "me", ["/whoami"], self_thread=True)
    bot, store = _bot(tmp_path, client)
    result = bot.poll_once()
    assert result.commands == 1
    assert client.sent
    assert "@me" in client.sent[-1][1]
    store.close()


def test_the_same_command_never_runs_twice(tmp_path):
    client = FakeClient(own_user_id="1", own_username="me")
    client.add_thread("t1", "me", ["/whoami"], self_thread=True)
    bot, store = _bot(tmp_path, client)
    bot.poll_once()
    second = bot.poll_once()
    assert second.commands == 0
    store.close()


def test_a_fingerprint_is_stable():
    one = fingerprint_for("t1", "1", "m1", "/help")
    two = fingerprint_for("t1", "1", "m1", "/help")
    assert one == two
    assert one != fingerprint_for("t1", "1", "m2", "/help")


def test_messages_from_other_people_are_ignored(tmp_path):
    client = FakeClient(own_user_id="1", own_username="me")
    client.add_thread("t1", "alice", ["/whoami"])
    bot, store = _bot(tmp_path, client)
    result = bot.poll_once()
    assert result.commands == 0
    assert client.sent == []
    store.close()
