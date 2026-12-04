"""The session layer — and what happens when Instagram revokes it.

Instagram kills a session without warning. The bot has to notice, stop
asking, and say so plainly; otherwise a dead cookie turns into a stream
of failures that Instagram reads as an attack.
"""

from __future__ import annotations

import json
import threading
import urllib.request

import pytest

from ibot.api import APIContext, serve
from ibot.client.fake import FakeClient
from ibot.client.ig import ApiClient, InstagramError
from ibot.media import MediaBot
from ibot.requests import RequestDesk
from ibot.session import SessionManager


class LoginRequired(Exception):
    """Stands in for the instagrapi error that carries the same name.

    The client looks the error up by name, so a plain exception with the
    right name behaves like the real one.
    """


class _RevokedClient:
    """A client whose every call says the session is gone."""

    user_id = 42
    username = "me"

    def __init__(self):
        self.calls = 0

    def user_info(self, user_id):  # noqa: ARG002
        self.calls += 1
        raise LoginRequired("login_required")


@pytest.fixture()
def manager(cfg):
    return SessionManager(cfg)


# --------------------------------------------------------------- the session
def test_a_new_session_is_not_dead_yet(manager):
    assert manager.alive
    assert manager.health()["dead"] is False


def test_a_revoked_session_is_marked_dead(manager):
    manager.mark_dead("session expired: LoginRequired")

    assert not manager.alive
    health = manager.health()
    assert health["dead"] is True
    assert health["needs_new_cookie"] is True
    assert health["ok"] is False
    assert "LoginRequired" in health["detail"]


def test_a_new_cookie_makes_the_session_alive_again(manager):
    manager.mark_dead("session expired")
    manager.mark_alive()

    assert manager.alive
    health = manager.health()
    assert health["dead"] is False
    assert health["needs_new_cookie"] is False


def test_the_client_tells_the_session_when_it_is_revoked():
    seen: list[str] = []
    api = ApiClient(_RevokedClient())
    api.on_session_expired = seen.append

    with pytest.raises(InstagramError) as exc:
        api.whoami()

    assert exc.value.needs_reauth is True
    assert seen and "login_required" in seen[0]


def test_a_rate_limit_is_not_a_dead_session():
    """A 403 is a refusal, not a revoked cookie.

    Treating one as a dead session would park the bot for hours over a
    single refused post.
    """

    class Forbidden(Exception):
        pass

    class _ForbiddenClient(_RevokedClient):
        def user_info(self, user_id):  # noqa: ARG002
            raise Forbidden("403 forbidden")

    seen: list[str] = []
    api = ApiClient(_ForbiddenClient())
    api.on_session_expired = seen.append

    with pytest.raises(InstagramError) as exc:
        api.whoami()

    assert exc.value.needs_reauth is False
    assert not seen


class _DeadApi:
    """An API client whose every call says the session is gone."""

    def pending_threads(self, amount=20):  # noqa: ARG002
        raise InstagramError("session expired: LoginRequired", needs_reauth=True)


class _LiveApi:
    """An API client that answers."""

    def pending_threads(self, amount=20):  # noqa: ARG002
        return []


def test_a_cookie_that_logs_in_but_does_not_work_is_caught(manager):
    """Instagram answers the login call even after it revoked the cookie.

    The login endpoint only reads the cookie, so it keeps naming the
    account. Only a call that needs a logged-in account tells the truth.
    """
    manager._api = _DeadApi()

    assert manager.verify() is False
    assert not manager.alive
    assert manager.health()["dead"] is True


def test_a_working_session_passes_the_check(manager):
    manager._api = _LiveApi()

    assert manager.verify() is True
    assert manager.alive
    assert manager.health()["dead"] is False


# ------------------------------------------------------------- the desk
def _desk(client, cfg, store, alive=True):
    cfg.set("requests.auto_accept", True)
    cfg.set("requests.gap_min", 0)
    cfg.set("requests.gap_max", 0)
    return RequestDesk(client, cfg, store, session_state=lambda: alive)


def test_the_desk_waits_when_the_session_is_gone(cfg, store):
    client = FakeClient(own_user_id="1", own_username="me")
    client.add_thread("r1", "alice", ["hey, let's collab"], pending=True)
    desk = _desk(client, cfg, store, alive=False)

    result = desk.check_once()

    # Nothing was asked: the inbox was never even read.
    assert result.seen == 0
    assert result.accepted == 0
    assert result.session_dead is True
    assert not client.approved
    assert desk.health()["session_alive"] is False


def test_the_desk_works_again_once_the_session_is_back(cfg, store):
    client = FakeClient(own_user_id="1", own_username="me")
    client.add_thread("r1", "alice", ["hey, let's collab"], pending=True)
    desk = _desk(client, cfg, store, alive=True)

    result = desk.check_once()

    assert result.accepted == 1
    assert result.session_dead is False
    assert desk.health()["session_alive"] is True


# -------------------------------------------------------- the automations
def test_the_automatic_actions_pause_when_the_session_is_gone(cfg, store, guardrails):
    client = FakeClient(own_user_id="1", own_username="me")
    media = MediaBot(client, cfg, store, guardrails, session_state=lambda: False)

    summary = media.run_once()

    assert "paused" in summary
    assert summary.get("posts_liked") is None


# ------------------------------------------------------------- the health
def _serve(session_state):
    ctx = APIContext(
        cfg=None,
        store=None,
        guardrails=None,
        token="test-token",
        started_at=0.0,
        session_state=session_state,
    )
    httpd = serve(ctx, port=0, host="127.0.0.1")
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


def test_the_health_endpoint_says_the_session_is_gone():
    httpd, base = _serve(
        lambda: {
            "ok": False,
            "dead": True,
            "needs_new_cookie": True,
            "username": "me",
            "detail": "the session expired — a new cookie is needed",
        }
    )
    try:
        with urllib.request.urlopen(f"{base}/api/health", timeout=5) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode())
    finally:
        httpd.shutdown()
        httpd.server_close()

    # The container is still fine — a revoked cookie is not a crash — but
    # the body says so.
    assert data["ok"] is False
    assert data["needs_new_cookie"] is True
    assert "hint" in data
    assert data["session"]["dead"] is True