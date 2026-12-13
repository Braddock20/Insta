"""The commands: following, unfollowing, and the graph around them."""

from __future__ import annotations

import pytest


def test_help_lists_the_commands(router):
    answer = router.run("/help")
    assert "/follow" in answer
    assert "/unfollowers" in answer
    assert "/unfollowall" in answer
    assert "/suggestions" in answer
    assert "/steal" in answer


def test_the_bot_has_no_other_commands(router):
    """Everything that is not about the follow graph is gone."""
    names = set(router.names())
    for gone in (
        "stories",
        "storylike",
        "like",
        "comment",
        "postphoto",
        "postvideo",
        "inbox",
        "send",
        "reply",
        "react",
        "notes",
        "notelike",
        "block",
        "mute",
        "collab",
        "acceptall",
        "feed",
        "reels",
        "publish",
    ):
        assert gone not in names, f"/{gone} should have been removed"


def test_an_unknown_command_suggests_alternatives(router):
    answer = router.run("/folow @someone")
    assert "Unknown command" in answer


def test_follow_and_unfollow_one_account(router, client):
    assert "✅" in router.run("/follow bob")
    assert "bob" in client.followed
    assert "✅" in router.run("/unfollow bob")
    assert "bob" in client.unfollowed


def test_whoami(router):
    answer = router.run("/whoami")
    assert "@me" in answer


def test_the_scan_reports_the_three_groups(router):
    """The scan says how many non-followers, mutuals and fans it found."""
    answer = router.run("/scan")
    assert "non-followers: 2" in answer
    assert "mutuals: 1" in answer
    assert "fans: 2" in answer


def test_nonfollowers_lists_the_ones_that_do_not_follow_back(router, client):
    router.run("/scan")
    answer = router.run("/nonfollowers")
    assert "@carol" in answer
    assert "@dave" in answer
    assert "@alice" not in answer


def test_mutuals_and_fans(router, client):
    router.run("/scan")
    assert "@alice" in router.run("/mutuals")
    fans = router.run("/fans")
    assert "@bob" in fans
    assert "@erin" in fans


def test_unfollowers_removes_the_non_followers(router, client):
    router.run("/scan")
    answer = router.run("/unfollowers")
    assert "unfollowed" in answer
    assert set(client.unfollowed) == {"carol", "dave"}


def test_unfollowers_dry_run_changes_nothing(router, client):
    router.run("/scan")
    answer = router.run("/unfollowers dry")
    assert "dry-run" in answer
    assert client.unfollowed == []


def test_unfollowall_asks_for_confirmation_first(router, client):
    router.run("/scan")
    answer = router.run("/unfollowall")
    assert "confirm" in answer
    assert client.unfollowed == []


def test_unfollowall_confirm_removes_everybody(router, client):
    router.run("/scan")
    answer = router.run("/unfollowall confirm")
    assert "unfollowed" in answer
    assert set(client.unfollowed) == {"alice", "carol", "dave"}


def test_the_whitelist_is_never_unfollowed(router, client, store):
    router.run("/scan")
    store.kv_set("unfollow:whitelist", "carol")
    router.run("/unfollowall confirm")
    assert "carol" not in client.unfollowed
    assert "alice" in client.unfollowed


def test_whitelist_add_and_remove(router, store):
    router.run("/whitelist add @alice")
    assert "alice" in router.run("/whitelist list")
    router.run("/whitelist remove @alice")
    assert "alice" not in router.run("/whitelist list")


def test_followback_follows_the_new_followers(router, client):
    router.run("/followback")
    # alice already follows back and is already followed — the bot only
    # picks up the new ones.
    assert "alice" not in client.followed
    assert "bob" in client.followed
    assert "erin" in client.followed
    assert "carol" not in client.followed


def test_suggestions_shows_the_list(router, client):
    client.set_suggestions(["zoe", "yan"])
    answer = router.run("/suggestions")
    assert "@zoe" in answer
    assert "@yan" in answer


def test_autofollow_switches_on_and_off(router, store):
    assert "OFF" in router.run("/autofollow status")
    router.run("/autofollow on")
    assert "ON" in router.run("/autofollow status")
    assert store.kv_get("auto:follow_suggestions") == "on"
    router.run("/autofollow off")
    assert "OFF" in router.run("/autofollow status")


def test_autofollow_run_follows_the_suggestions(router, client):
    client.set_suggestions(["zoe"])
    answer = router.run("/autofollow run")
    assert "followed" in answer
    assert "zoe" in client.followed


def test_steal_dry_run_lists_the_accounts(router, client):
    """Another account's followers are read, and nothing is followed."""
    client.set_user_graph("mallory", followers=["zoe", "yan", "alice"])
    answer = router.run("/steal mallory --dry")
    assert "dry-run" in answer
    assert client.followed == []
    assert "@zoe" in answer
    assert "@yan" in answer


def test_steal_never_follows_the_accounts_you_already_follow(router, client):
    client.set_user_graph("mallory", followers=["zoe", "yan", "alice"])
    answer = router.run("/steal mallory --dry")
    assert "@alice" not in answer


def test_the_switches_are_honoured(router, client, cfg):
    cfg.set("follow.enabled", False)
    cfg.set("unfollow.enabled", False)
    cfg.set("steal.enabled", False)
    assert "switched off" in router.run("/follow bob")
    assert "switched off" in router.run("/unfollow bob")
    assert "switched off" in router.run("/steal mallory")
    assert client.followed == []
    assert client.unfollowed == []


def test_the_action_caps_are_respected(router, client, cfg):
    cfg.set("behaviour.action_caps", {"follow": {"hourly": 0, "daily": 1}, "unfollow": {"hourly": 0, "daily": 0}})
    router.run("/follow bob")
    answer = router.run("/follow carol")
    assert "budget" in answer or "cap" in answer
    assert "carol" not in client.followed
