"""Accuracy: the picture of the account has to be right.

Three things were wrong before this, and all three of them led to the
bot removing the wrong people:

* the database only ever *added* accounts, so somebody who unfollowed
  you stayed a follower forever;
* the filters that were supposed to skip private and verified accounts
  were reading fields the database never stored;
* the list was taken once and then acted on, so anybody who followed
  back in the meantime was removed anyway.
"""

from __future__ import annotations

from ibot.bulk import Scanner
from ibot.client.base import Profile
from ibot.client.fake import FakeClient
from ibot.commands import CommandRouter


# --------------------------------------------------------------- the stub
class _StubIG:
    """The bit of instagrapi the Python engine talks to."""

    def __init__(self, followers: list[dict], following: list[dict]):
        self.followers = followers
        self.following = following

    def private_request(self, endpoint, params=None):  # noqa: ARG002
        if endpoint.endswith("/followers/"):
            return {"users": self.followers}
        return {"users": self.following}


class _StubClient:
    """A client with a fixed follower list."""

    def __init__(
        self,
        followers: list[dict] | None = None,
        following: list[dict] | None = None,
        follower_count: int | None = None,
        following_count: int | None = None,
    ):
        self.cl = _StubIG(list(followers or []), list(following or []))
        self.risk = None
        self.follower_count = (
            follower_count if follower_count is not None else len(self.cl.followers)
        )
        self.following_count = (
            following_count if following_count is not None else len(self.cl.following)
        )

    def whoami(self) -> Profile:
        return Profile(
            user_id="42",
            username="me",
            follower_count=self.follower_count,
            following_count=self.following_count,
        )

    def user_id(self, username: str) -> str:
        return "42"


def _rows(*names: str) -> list[dict]:
    return [{"pk": str(100 + i), "username": n, "full_name": n} for i, n in enumerate(names)]


# ------------------------------------------------------- the stale flag
def test_a_fresh_scan_removes_the_accounts_that_unfollowed_you(store):
    store.replace_connections("followers", _rows("alice", "bob"))
    store.replace_connections("following", _rows("alice", "bob"))

    assert len(store.connections("mutuals")) == 2

    # Bob unfollows you. The next scan is the truth.
    store.replace_connections("followers", _rows("alice"))

    assert [r["username"] for r in store.connections("mutuals")] == ["alice"]
    assert [r["username"] for r in store.connections("fans")] == []
    assert [r["username"] for r in store.connections("nonfollowers")] == ["bob"]


def test_the_scan_keeps_the_other_half_of_the_graph(store):
    store.replace_connections("following", _rows("alice", "bob"))
    store.replace_connections("followers", _rows("alice", "bob", "carol"))

    counts = store.connection_counts()
    assert counts["followers"] == 3
    assert counts["following"] == 2


def test_the_private_and_verified_flags_are_stored(store):
    store.replace_connections(
        "followers",
        [
            {"pk": "1", "username": "vip", "is_verified": True},
            {"pk": "2", "username": "secret", "is_private": True},
            {"pk": "3", "username": "plain"},
        ],
    )
    rows = {r["username"]: r for r in store.connections("followers")}
    assert rows["vip"]["is_verified"] == 1
    assert rows["secret"]["is_private"] == 1
    assert rows["plain"]["is_verified"] == 0


# ------------------------------------------------------- the short list
def test_a_scan_that_came_back_short_says_so(cfg, store):
    client = _StubClient(
        followers=_rows("alice", "bob"),
        following=_rows("alice"),
        follower_count=500,
        following_count=1,
    )
    scanner = Scanner(client, store, cfg)
    summary = scanner.scan(kinds=("followers", "following"), user_id="42")

    assert summary["ok"] is False
    followers = summary["lists"]["followers"]
    assert followers["complete"] is False
    assert followers["expected"] == 500
    assert any("followers" in w for w in summary["warnings"])


def test_a_scan_that_matches_the_profile_is_complete(cfg, store):
    client = _StubClient(followers=_rows("alice", "bob"), following=_rows("alice"))
    scanner = Scanner(client, store, cfg)
    summary = scanner.scan(kinds=("followers", "following"), user_id="42")

    assert summary["ok"] is True
    assert summary["lists"]["followers"]["complete"] is True
    assert summary["nonfollowers"] == 0


def test_the_scan_fills_the_database(cfg, store):
    client = _StubClient(followers=_rows("alice"), following=_rows("alice", "bob"))
    scanner = Scanner(client, store, cfg)
    scanner.scan(kinds=("followers", "following"), user_id="42")

    assert [r["username"] for r in store.connections("nonfollowers")] == ["bob"]


# ------------------------------------------------------------ the sorting
def _router(client, cfg, store):
    cfg.set("unfollow.gap_min", 0)
    cfg.set("unfollow.gap_max", 0)
    cfg.set("unfollow.breather_every", 0)
    return CommandRouter(client, cfg, store=store)


def test_the_oldest_follows_come_first(client, cfg, store):
    # Instagram hands the following list back newest-first, so the tail of
    # it is the accounts you followed longest ago.
    store.replace_connections(
        "following",
        [
            {"pk": "1", "username": "newest"},
            {"pk": "2", "username": "middle"},
            {"pk": "3", "username": "oldest"},
        ],
    )
    store.replace_connections("followers", [])

    router = _router(client, cfg, store)
    answer = router.run("/nonfollowers --sort oldest").text

    assert answer.index("@oldest") < answer.index("@middle") < answer.index("@newest")


def test_the_newest_follows_come_first_when_asked(client, cfg, store):
    store.replace_connections(
        "following",
        [
            {"pk": "1", "username": "newest"},
            {"pk": "2", "username": "oldest"},
        ],
    )
    store.replace_connections("followers", [])

    router = _router(client, cfg, store)
    answer = router.run("/nonfollowers --sort newest").text

    assert answer.index("@newest") < answer.index("@oldest")


def test_the_list_can_be_ordered_by_name(client, cfg, store):
    store.replace_connections(
        "following",
        [
            {"pk": "1", "username": "zoe"},
            {"pk": "2", "username": "adam"},
        ],
    )
    store.replace_connections("followers", [])

    router = _router(client, cfg, store)
    answer = router.run("/nonfollowers --sort name").text

    assert answer.index("@adam") < answer.index("@zoe")


# ----------------------------------------------------------- the filters
def test_private_and_verified_accounts_can_be_left_out(client, cfg, store):
    store.replace_connections(
        "following",
        [
            {"pk": "1", "username": "vip", "is_verified": True},
            {"pk": "2", "username": "secret", "is_private": True},
            {"pk": "3", "username": "plain"},
        ],
    )
    store.replace_connections("followers", [])

    router = _router(client, cfg, store)
    answer = router.run("/nonfollowers --skip private,verified").text

    assert "@plain" in answer
    assert "@vip" not in answer
    assert "@secret" not in answer


def test_the_whitelist_is_never_removed(client, cfg, store):
    store.replace_connections("following", _rows("friend", "stranger"))
    store.replace_connections("followers", [])
    cfg.set("unfollow.whitelist", "friend")

    router = _router(client, cfg, store)
    answer = router.run("/nonfollowers").text

    assert "@stranger" in answer
    assert "@friend" not in answer


# ------------------------------------------------- the safety before the act
class _FollowsBackClient(FakeClient):
    """Everybody in this fake follows back."""

    def friendship_status(self, user_id: str) -> tuple[bool, bool]:
        return (True, True)


def test_an_account_that_followed_back_is_not_removed(client, cfg, store):
    store.replace_connections("following", _rows("ghost"))
    store.replace_connections("followers", [])

    router = _router(_FollowsBackClient(own_user_id="1", own_username="me"), cfg, store)
    answer = router.run("/unfollowers").text

    assert "unfollowed 0" in answer
    assert "they follow back" in answer


def test_an_account_that_does_not_follow_back_is_removed(client, cfg, store):
    # The fake knows the live friendship state: you follow ghost, ghost
    # does not follow back.
    client._profiles["ghost"] = Profile(user_id="777", username="ghost", full_name="ghost")
    client.set_graph(followers=[], following=["ghost"])
    store.replace_connections("following", [{"pk": "777", "username": "ghost"}])
    store.replace_connections("followers", [])

    router = _router(client, cfg, store)
    answer = router.run("/unfollowers").text

    assert "unfollowed 1" in answer
    assert client.unfollowed == ["ghost"]


def test_the_cleanup_is_switched_off_by_the_config(client, cfg, store):
    store.replace_connections("following", _rows("ghost"))
    store.replace_connections("followers", [])
    cfg.set("unfollow.enabled", False)

    router = _router(client, cfg, store)
    answer = router.run("/unfollowers")

    assert "switched off" in answer
    assert not client.unfollowed


def test_a_dry_run_removes_nothing(client, cfg, store):
    store.replace_connections("following", _rows("ghost"))
    store.replace_connections("followers", [])
    cfg.set("unfollow.dry_run", True)

    router = _router(client, cfg, store)
    answer = router.run("/unfollowers").text

    assert "dry-run" in answer
    assert not client.unfollowed
