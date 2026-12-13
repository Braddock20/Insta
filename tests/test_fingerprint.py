"""The fingerprint: one phone, one session, and a small door for reading.

These tests pin the three things that were getting the account noticed:

* the phone the bot wears is the one the cookie belongs to, and it is the
  same phone on every start;
* a read goes out through the small door - two cookies, five headers and
  no token - because the big door is slow and starts answering with
  empty lists;
* a picture that is not the whole truth never turns into a removal.
"""

from __future__ import annotations

import json
import urllib.request

from ibot.bulk import BulkEngine, LightReader, Scanner
from ibot.client.fake import FakeClient
from ibot.protocol import ProtocolManager
from ibot.session import SessionManager

# Made up values. The repository is public, so the real device id, the
# real machine id and the real account id stay out of it - they are not
# secrets, but they do say which phone and which account this is.
IG_DID = "11111111-2222-4333-8444-555555555555"
MID = "AAAAAAAAAAAAAAAAAAAA"


class _Live:
    """A stand-in for an authenticated instagrapi client."""

    def __init__(self):
        self.cookie_dict = {
            "sessionid": "12345678901:abc:27:def",
            "csrftoken": "token",
            "ds_user_id": "12345678901",
            "ig_did": IG_DID,
            "mid": MID,
        }
        self.authorization_data = {}
        self.settings = {"user_agent": "Instagram 449.0.0.52.84 Android"}
        self.app_id = "567067343352427"
        self.uuid = "6171c525-8b7"
        self.android_device_id = "android-d591"
        self.user_id = "12345678901"
        self.private = type(
            "Private",
            (),
            {
                "headers": {
                    "X-IG-Device-ID": "6171c525-8b7",
                    "X-IG-Android-ID": "android-d591",
                    "X-IG-WWW-Claim": "0",
                    "X-MID": "None",
                    "Authorization": "Bearer IGT:2:abc",
                }
            },
        )()


def _engine(cfg) -> BulkEngine:
    client = FakeClient()
    client.cl = _Live()
    return BulkEngine(cfg, client)


# ----------------------------------------------------------------- the phone
def test_the_phone_comes_from_the_cookie(cfg):
    """The cookie knows which phone this is. The bot wears that one."""
    device = ProtocolManager(cfg).device_identity({"ig_did": IG_DID, "mid": MID})
    assert device.uuid == IG_DID
    assert device.mid == MID


def test_the_phone_is_the_same_one_tomorrow(cfg):
    """A restart must not invent a second phone for the same cookie."""
    first = ProtocolManager(cfg).device_identity({"ig_did": IG_DID, "mid": MID})
    # A new manager is a new process: the same session file is read.
    second = ProtocolManager(cfg)
    second.restore()
    again = second.device_identity({})
    assert again.uuid == first.uuid
    assert again.phone_id == first.phone_id
    assert again.android_device_id == first.android_device_id


def test_the_phone_survives_a_lost_file(cfg, tmp_path):
    """The service runs on a disk that does not survive a deploy.

    An id that is only remembered in a file is a new id every time the
    container is replaced, and a phone that changes its id when it
    restarts is not one phone. The ids are worked out from the cookie.
    """
    first = ProtocolManager(cfg).device_identity({"ig_did": IG_DID})
    # A fresh process on a fresh disk: nothing remembered, only the cookie.
    fresh = ProtocolManager(cfg).device_identity({"ig_did": IG_DID})
    assert fresh.uuid == first.uuid
    assert fresh.phone_id == first.phone_id
    assert fresh.android_device_id == first.android_device_id


def test_the_phone_goes_on_the_client(cfg):
    client = FakeClient()
    client.cl = type("Cl", (), {"settings": {}, "uuid": "", "phone_id": ""})()
    device = ProtocolManager(cfg).device_identity({"ig_did": IG_DID, "mid": MID})
    ProtocolManager(cfg).apply_device(client.cl, device)
    assert client.cl.uuid == IG_DID
    assert client.cl.mid == MID
    assert client.cl.settings["uuids"]["uuid"] == IG_DID


# -------------------------------------------------------------- the reading
def test_the_reading_session_is_small(cfg):
    """A read claims only what it can prove."""
    session = _engine(cfg).session()
    headers = session["read_headers"]
    assert set(headers) == {"User-Agent", "X-IG-App-ID", "Accept", "X-CSRFToken"}
    assert "Authorization" not in headers
    assert "X-IG-Device-ID" not in headers
    assert "X-MID" not in headers
    assert "X-IG-WWW-Claim" not in headers


def test_the_reading_jar_is_two_cookies(cfg):
    """The browser cookies are refused by the API host. They stay out."""
    read_cookie = _engine(cfg).session()["read_cookie"]
    assert read_cookie == "sessionid=12345678901:abc:27:def; csrftoken=token"
    for name in ("ds_user_id", "datr", "rur"):
        assert name not in read_cookie, name


def test_the_light_reader_sends_five_headers():
    reader = LightReader("sid", "tok")
    assert reader.headers() == {
        "User-Agent": reader.user_agent,
        "X-IG-App-ID": reader.app_id,
        "Accept": "*/*",
        "X-CSRFToken": "tok",
    }
    assert reader.cookies() == {"sessionid": "sid", "csrftoken": "tok"}


def test_the_writing_session_still_carries_the_app(cfg):
    """An action is an action: it keeps the full fingerprint."""
    session = _engine(cfg).session()
    assert session["headers"]["X-IG-Device-ID"] == "6171c525-8b7"
    assert session["authorization"].startswith("Bearer IGT:2:")


# ------------------------------------------------------------- the truth
def test_an_empty_list_is_never_the_truth(cfg):
    """Instagram answers a request it distrusts with an empty list."""
    scanner = Scanner(None, None, cfg)
    assert scanner._looks_complete(0, 0) is False
    assert scanner._looks_complete(0, 900) is False
    assert scanner._looks_complete(880, 900) is True


def test_a_list_that_lost_half_of_itself_is_not_the_truth(cfg):
    scanner = Scanner(None, None, cfg)
    assert scanner._looks_complete(10, 0) is True
    assert scanner._looks_complete(10, 40) is False


def test_nobody_is_removed_when_the_picture_is_not_whole(router, client, monkeypatch):
    """A thin picture must never turn into a mass removal."""

    def thin(*args, **kwargs):
        return {
            "ok": False,
            "lists": {
                "followers": {
                    "ok": True,
                    "complete": False,
                    "count": 0,
                    "expected": 6316,
                },
                "following": {"ok": True, "complete": True, "count": 3, "expected": 3},
            },
        }

    monkeypatch.setattr(router.scanner, "scan", thin)
    answer = router.run("/unfollowers")
    assert "nobody is removed" in answer
    assert client.unfollowed == []


def test_nobody_is_removed_when_the_scan_did_not_finish(router, client, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("Instagram did not answer")

    monkeypatch.setattr(router.scanner, "scan", broken)
    answer = router.run("/unfollowers")
    assert "nobody is removed" in answer
    assert client.unfollowed == []


# ------------------------------------------------------------- the cookie
def test_the_cookie_can_be_pasted_whole(cfg, monkeypatch):
    """People paste the whole cookie line, and it has to work."""
    monkeypatch.setenv(
        "IGBOT_SESSIONID",
        f"csrftoken=abc; ig_did={IG_DID}; mid={MID}; sessionid=12345678901:x:27:y",
    )
    manager = SessionManager(cfg)
    assert manager._sessionid() == "12345678901:x:27:y"
    assert manager._cookie_map()["ig_did"] == IG_DID


def test_a_bare_sessionid_still_works(cfg, monkeypatch):
    monkeypatch.setenv("IGBOT_SESSIONID", "12345678901:x:27:y")
    assert SessionManager(cfg)._sessionid() == "12345678901:x:27:y"


def test_the_installer_saves_the_cookie_and_signs_in(cfg, monkeypatch):
    manager = SessionManager(cfg)
    monkeypatch.setattr(manager, "open", lambda: None)
    monkeypatch.setattr(manager, "verify", lambda: True)
    result = manager.install_cookie("csrftoken=abc; sessionid=12345678901:x:27:y")
    assert result["ok"] is True
    saved = json.loads(manager.settings_path.read_text(encoding="utf-8"))
    assert "sessionid=12345678901:x:27:y" in saved["installed_cookie"]
    assert manager._sessionid() == "12345678901:x:27:y"


def test_the_real_csrf_token_goes_into_the_jar(cfg, monkeypatch):
    """The library makes up a csrf token; the cookie knows the real one."""
    monkeypatch.setenv("IGBOT_SESSIONID", "csrftoken=REAL; sessionid=12345678901:x:27:y")
    manager = SessionManager(cfg)

    class _Jar:
        """A stand-in for the cookie jar, which has a set() of its own."""

        def __init__(self):
            self.stored = {}

        def set(self, name, value):
            self.stored[name] = value

    class _Private:
        def __init__(self):
            self.cookies = _Jar()

    class _Client:
        def __init__(self):
            self.private = _Private()
            self._token = "made-up"

    client = _Client()
    manager._put_the_real_token(client)
    assert client.private.cookies.stored["csrftoken"] == "REAL"
    assert client._token == "REAL"


def test_the_api_takes_a_new_cookie(cfg):
    """The cookie can be posted, so a new one never needs a redeploy."""
    from ibot.api import APIContext, serve

    got = {}

    def install(raw):
        got["cookie"] = raw
        return {"ok": True, "detail": "saved"}

    ctx = APIContext(cfg=cfg, store=None, token="secret", session_install=install)
    server = serve(ctx, port=0)
    port = server.server_address[1]
    try:
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/session",
            data=json.dumps({"cookie": "sessionid=abc"}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer secret",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            body = json.loads(response.read().decode("utf-8"))
        assert body["ok"] is True
        assert got["cookie"] == "sessionid=abc"
    finally:
        server.shutdown()
