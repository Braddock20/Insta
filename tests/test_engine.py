"""The fast engine — the identity it speaks with.

The engine is a faster way of walking the same lists the library walks.
It is only allowed to do that if it looks like the same client: the same
device headers, the same cookie jar, the same Authorization header. A
request that carries the same sessionid but a different fingerprint is a
request from a stranger, and Instagram notices strangers in minutes.
"""

from __future__ import annotations

from ibot.bulk import BulkEngine
from ibot.client.fake import FakeClient


class _LiveClient:
    """A stand-in for an authenticated instagrapi client."""

    def __init__(self):
        self.cookie_dict = {
            "sessionid": "57014374477:abc:27:def",
            "csrftoken": "token",
            "ds_user_id": "57014374477",
            "ig_did": "device",
            "mid": "middle",
        }
        self.authorization_data = {}
        self.settings = {"user_agent": "Instagram 449.0.0.52.84 Android"}
        self.app_id = "567067343352427"
        self.uuid = "6171c525-8b7"
        self.android_device_id = "android-d591"
        self.user_id = "57014374477"
        self.ig_www_claim = "hmac.claim"
        self.private = type(
            "Private",
            (),
            {
                "headers": {
                    "X-IG-Device-ID": "6171c525-8b7",
                    "X-IG-Android-ID": "android-d591",
                    "X-IG-App-ID": "567067343352427",
                    "Host": "i.instagram.com",
                    "Authorization": "Bearer IGT:2:abc",
                }
            },
        )()


def _engine(cfg) -> BulkEngine:
    client = FakeClient()
    client.cl = _LiveClient()
    return BulkEngine(cfg, client)


def test_the_engine_carries_the_device_headers(cfg):
    session = _engine(cfg).session()
    assert session["headers"]["X-IG-Device-ID"] == "6171c525-8b7"
    assert session["headers"]["X-IG-Android-ID"] == "android-d591"


def test_the_engine_carries_the_whole_cookie_jar(cfg):
    """The app sends every cookie it has. So does the engine now."""
    cookie = _engine(cfg).session()["cookie"]
    for name in ("sessionid", "csrftoken", "ds_user_id", "ig_did", "mid"):
        assert f"{name}=" in cookie, name


def test_the_engine_carries_the_authorization_header(cfg):
    assert _engine(cfg).session()["authorization"].startswith("Bearer IGT:2:")


def test_the_engine_carries_the_device_identity_for_actions(cfg):
    session = _engine(cfg).session()
    assert session["uuid"] == "6171c525-8b7"
    assert session["device_id"] == "android-d591"
    assert session["own_user_id"] == "57014374477"
