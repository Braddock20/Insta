"""The collaboration invitations."""

from __future__ import annotations

from ibot.collab import CollabBot
from ibot.invites import extract_media_id, invite_key, looks_like_invite


def _bot(client, cfg, store, guardrails):
    return CollabBot(client, cfg, store, guardrails)


# ------------------------------------------------------------- the detector
def test_an_invitation_is_recognised():
    assert looks_like_invite("@brand invited you to collaborate on a post")
    assert looks_like_invite("Want to collaborate with you?")
    assert looks_like_invite("you were invited you to be a collaborator")


def test_an_ordinary_message_is_not_an_invitation():
    assert not looks_like_invite("hello, how much is it?")
    assert not looks_like_invite("our collaboration policy is attached")


def test_the_invite_card_is_recognised_by_its_item_type():
    assert looks_like_invite("", "collab_invite")


def test_the_media_id_is_pulled_out_of_the_link():
    assert extract_media_id("see https://www.instagram.com/p/Cxyz123/") == "Cxyz123"
    assert extract_media_id("no link here") == ""


def test_the_same_invitation_gets_the_same_key():
    first = invite_key("brand", "", "t1", "invited you to collaborate")
    second = invite_key("brand", "", "t1", "invited you to collaborate")
    assert first == second
    assert first != invite_key("other", "", "t1", "invited you to collaborate")


# ---------------------------------------------------------------- the bot
def test_the_invitations_are_found(client, cfg, store, guardrails):
    client.add_collaboration_invite(
        "brand", "invited you to collaborate", pending=True, thread_id="t2"
    )
    bot = _bot(client, cfg, store, guardrails)
    invites = bot.pending()
    assert len(invites) == 1
    assert invites[0].owner_username == "brand"
    assert invites[0].pending is True


def test_nothing_is_accepted_while_the_toggle_is_off(client, cfg, store, guardrails):
    client.add_collaboration_invite(
        "brand", "invited you to collaborate", pending=True, thread_id="t2"
    )
    bot = _bot(client, cfg, store, guardrails)
    summary = bot.run_once()
    # the toggle is off, so the inbox is not even read for invitations
    assert summary.found == 0
    assert summary.accepted == 0
    assert client.collabs_accepted == []


def test_a_rehearsal_changes_nothing(client, cfg, store, guardrails):
    store.kv_set("auto:collab", "on")
    client.add_collaboration_invite(
        "brand", "invited you to collaborate", pending=True, thread_id="t2"
    )
    bot = _bot(client, cfg, store, guardrails)
    summary = bot.run_once()
    assert summary.accepted == 0
    assert summary.skipped == 1
    assert client.collabs_accepted == []
    # the owner is told what would have happened
    assert any("rehearsal" in text for _, text in client.sent)


def test_the_invitation_is_accepted_and_both_are_told(client, cfg, store, guardrails):
    store.kv_set("auto:collab", "on")
    cfg.set("collab.dry_run", False)
    client.add_collaboration_invite(
        "brand", "invited you to collaborate", pending=True, thread_id="t2"
    )
    bot = _bot(client, cfg, store, guardrails)
    summary = bot.run_once()
    assert summary.accepted == 1
    assert client.collabs_accepted == ["brand"]
    # the inviter got the answer, the owner got the notice. The
    # private API only opens the conversation, so the honest answer is the
    # one for a request that still needs a tap in the app.
    assert (
        "t2",
        "Thanks for the collaboration invite — accepted. Looking forward to it!",
    ) in client.sent
    assert any(target == "me" and "collaboration invite" in text for target, text in client.sent)


def test_the_same_invitation_is_never_handled_twice(client, cfg, store, guardrails):
    store.kv_set("auto:collab", "on")
    cfg.set("collab.dry_run", False)
    client.add_collaboration_invite(
        "brand", "invited you to collaborate", pending=True, thread_id="t2"
    )
    bot = _bot(client, cfg, store, guardrails)
    assert bot.run_once().accepted == 1
    assert bot.run_once().found == 0
    assert client.collabs_accepted == ["brand"]


def test_the_allowlist_decides_who_may_be_accepted(client, cfg, store, guardrails):
    store.kv_set("auto:collab", "on")
    cfg.set("collab.dry_run", False)
    cfg.set("collab.allowlist", "studio")
    client.add_collaboration_invite(
        "brand", "invited you to collaborate", pending=True, thread_id="t2"
    )
    bot = _bot(client, cfg, store, guardrails)
    summary = bot.run_once()
    assert summary.accepted == 0
    assert summary.skipped == 1
    assert client.collabs_accepted == []


def test_the_blocklist_keeps_the_bot_away(client, cfg, store, guardrails):
    store.kv_set("auto:collab", "on")
    cfg.set("collab.dry_run", False)
    cfg.set("collab.blocklist", "brand")
    client.add_collaboration_invite(
        "brand", "invited you to collaborate", pending=True, thread_id="t2"
    )
    bot = _bot(client, cfg, store, guardrails)
    assert bot.run_once().accepted == 0
    assert client.collabs_accepted == []


def test_the_daily_cap_stops_the_bot(client, cfg, store, guardrails):
    store.kv_set("auto:collab", "on")
    cfg.set("collab.dry_run", False)
    cfg.set("collab.daily_cap", 1)
    client.add_collaboration_invite(
        "brand", "invited you to collaborate", pending=True, thread_id="t2"
    )
    client.add_collaboration_invite(
        "studio", "invited you to collaborate", pending=True, thread_id="t4"
    )
    bot = _bot(client, cfg, store, guardrails)
    summary = bot.run_once()
    assert summary.accepted == 1
    assert summary.skipped == 1


def test_the_web_path_is_a_real_accept(client, cfg, store, guardrails):
    store.kv_set("auto:collab", "on")
    cfg.set("collab.dry_run", False)
    client.add_collaboration_invite(
        "brand", "", media_id="18078920227752107", thread_id="t2"
    )
    bot = _bot(client, cfg, store, guardrails)
    summary = bot.run_once()
    assert summary.accepted == 1
    assert client.collabs_accepted == ["brand"]
    # a real accept gets the "accepted!" answer
    assert (
        "t2",
        "Thanks for the collaboration invite — accepted! 🙌",
    ) in client.sent


def test_the_lists_can_be_changed_at_runtime(client, cfg, store, guardrails):
    bot = _bot(client, cfg, store, guardrails)
    store.kv_set("collab:allowlist", "studio")
    assert bot.allowlist() == ["studio"]
    store.kv_set("collab:allowlist", "")
    assert bot.allowlist() == []


# ------------------------------------------------------- the live client
class _RawUser:
    def __init__(self, pk, username):
        self.pk = pk
        self.username = username


class _RawMessage:
    def __init__(self, mid, thread_id, text, user_id, item_type="text"):
        self.id = mid
        self.thread_id = thread_id
        self.text = text
        self.user_id = user_id
        self.timestamp = 1700000000
        self.item_type = item_type


class _RawThread:
    def __init__(self, tid, users, messages):
        self.id = tid
        self.users = users
        self.messages = messages
        self.thread_title = users[0].username
        self.is_group = False
        self.pending = False
        self.read_state = 1
        self.last_activity_at = 1700000000


class _StubInstagram:
    """Just enough of the instagrapi client to read the inbox."""

    def __init__(self, threads=(), pending=()):
        self.user_id = "1"
        self._threads = list(threads)
        self._pending = list(pending)

    def direct_threads(self, amount=20, box=None):
        return self._threads[:amount]

    def direct_pending_inbox(self, amount=20):
        return self._pending[:amount]


def test_the_live_client_finds_the_invitation(cfg):
    from ibot.client.ig import ApiClient

    brand = _RawUser("7", "brand")
    thread = _RawThread(
        "t9",
        [brand],
        [_RawMessage("m1", "t9", "hey, invited you to collaborate on a post", "7")],
    )
    api = ApiClient(_StubInstagram(threads=[thread]), cfg)
    invites = api.collaboration_invites()
    assert len(invites) == 1
    assert invites[0].owner_username == "brand"
    assert invites[0].pending is False
    assert invites[0].thread_id == "t9"


def test_the_live_client_ignores_ordinary_messages(cfg):
    from ibot.client.ig import ApiClient

    alice = _RawUser("8", "alice")
    thread = _RawThread("t10", [alice], [_RawMessage("m2", "t10", "hello there", "8")])
    api = ApiClient(_StubInstagram(threads=[thread]), cfg)
    assert api.collaboration_invites() == []


def test_a_message_request_is_marked_as_pending(cfg):
    from ibot.client.ig import ApiClient

    brand = _RawUser("7", "brand")
    thread = _RawThread(
        "t11", [brand], [_RawMessage("m3", "t11", "invited you to collaborate", "7")]
    )
    api = ApiClient(_StubInstagram(pending=[thread]), cfg)
    invites = api.collaboration_invites()
    assert len(invites) == 1
    assert invites[0].pending is True


def test_the_scan_is_throttled(client, cfg, store, guardrails):
    client.add_collaboration_invite(
        "brand", "invited you to collaborate", pending=True, thread_id="t2"
    )
    bot = _bot(client, cfg, store, guardrails)
    assert len(bot.pending()) == 1
    # the second scan inside the interval does not ask Instagram again
    assert bot.pending() == []
    # but a person who asks for the list gets a fresh one
    assert len(bot.pending(force=True)) == 1


def test_the_owner_is_told_once_about_a_rehearsal(client, cfg, store, guardrails):
    store.kv_set("auto:collab", "on")
    cfg.set("collab.scan_interval_seconds", 0)
    client.add_collaboration_invite(
        "brand", "invited you to collaborate", pending=True, thread_id="t2"
    )
    bot = _bot(client, cfg, store, guardrails)
    bot.run_once()
    first = len(client.sent)
    assert first == 1
    bot.run_once()
    assert len(client.sent) == first
