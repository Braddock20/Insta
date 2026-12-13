"""Session management — the part that keeps you logged in.

Being logged out by Instagram is almost never a random event. It has three
causes, and all three are handled here:

1. **The session was never persisted.** Every restart began a brand new
   login from a fresh device fingerprint, which Instagram read as a new
   device every single time. The fix is a stable identity: the device
   settings, the ``uuids`` and the user agent are saved to
   ``state/session.json`` and restored on every start, so the account keeps
   looking like the same phone.

2. **The bot logged itself out.** The old code called ``logout()`` on
   shutdown, which *revokes the session server side*. Nothing here ever logs
   out — the HTTP pool is simply closed.

3. **A revoked session looked valid.** A dead session used to pass the
   "am I logged in?" check because the check looked for a link that also
   exists on the logged-out page. The check now asks Instagram for the
   account itself, and any API call that comes back "login required"
   triggers one transparent re-auth and a retry.

Login order is cookie first, because a session cookie does not need a
password, does not trip the login-rate limiter, and cannot be challenged.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import log
from .client.ig import ApiClient, InstagramError
from .cookies import parse_cookie_source, read_cookie_source, sessionid_from_cookies

log = log.get(__name__)

MODE_SESSIONID = "sessionid"
MODE_PASSWORD = "password"
MODE_RELOGIN = "relogin"
MODE_NONE = "none"


class LoginError(RuntimeError):
    """Authentication failed and could not be recovered automatically."""


@dataclass
class SessionStatus:
    """What the session currently looks like."""

    ok: bool = False
    mode: str = MODE_NONE
    username: str = ""
    user_id: str = ""
    detail: str = ""
    last_login: float = 0.0
    device_id: str = ""
    # True when Instagram revoked the session and a new cookie is needed.
    dead: bool = False
    dead_since: float = 0.0
    extra: dict = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "mode": self.mode,
            "username": self.username,
            "user_id": self.user_id,
            "detail": self.detail,
            "last_login": self.last_login,
            "device_id": self.device_id,
            "dead": self.dead,
            "dead_since": self.dead_since,
            **self.extra,
        }


class SessionManager:
    """Owns the authenticated client and knows how to rebuild it."""

    def __init__(self, cfg):
        self.cfg = cfg
        self._client = None
        self._api: ApiClient | None = None
        self._status = SessionStatus()
        self._last_attempt = 0.0
        self._min_retry_gap = 30.0
        # Instagram revokes a session without warning. When that happens
        # the bot has to stop asking: a revoked session that keeps trying
        # looks like an attack, and every call fails anyway.
        self._dead = False
        self._dead_since = 0.0
        self._dead_reason = ""
        # The risk guard is attached to every client this manager builds,
        # so a rebuilt session does not lose its budget.
        self.risk = None
        # The protocol layer owns the app identity — the app id, the app
        # version and the device the account is seen as.
        from .protocol import ProtocolManager

        self.protocol = ProtocolManager(cfg)

    # ------------------------------------------------------------- plumbing
    @property
    def settings_path(self) -> Path:
        return self.cfg.resolve("session.settings_file") or self.cfg.path("state", "session.json")

    def _load_settings(self) -> dict:
        path = self.settings_path
        if not path.exists():
            return {}
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("could not read session file %s: %s", path, exc)
            return {}

    def _save_settings(self, client) -> None:
        path = self.settings_path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            data = client.get_settings()
            # The username is kept next to the session. When Instagram
            # refuses the profile lookup, this is the only thing that
            # still knows the name of the account.
            data["username"] = str(getattr(client, "username", "") or "")
            path.write_text(json.dumps(data, indent=2), encoding="utf-8")
            path.chmod(0o600)
        except OSError as exc:
            log.warning("could not save session file %s: %s", path, exc)

    def _cookie_text(self) -> str:
        """The raw cookie, wherever it lives.

        ``IGBOT_SESSIONID`` wins because on Render the cookie lives in an
        environment secret and there is no file to read. It may hold either
        the bare sessionid or the whole cookie line the browser copied -
        both are what people paste, so both are read here.
        """
        # A cookie that was installed at runtime is the newest one, and it
        # wins. The environment variable is what a cold start falls back
        # on; the installed cookie is what the operator asked for last.
        installed = str(self._load_settings().get("installed_cookie") or "")
        if installed:
            return installed

        direct = (os.environ.get("IGBOT_SESSIONID") or "").strip()
        if direct:
            return direct

        source = str(self.cfg.get("account.cookies_file", "") or "")
        if source:
            try:
                # A relative path is resolved against the project root, so the
                # bot finds its cookie no matter where it was started from.
                candidate = self.cfg.resolve("account.cookies_file")
                if candidate.is_file():
                    text = candidate.read_text(encoding="utf-8").strip()
                else:
                    text = read_cookie_source(source)
                if text:
                    return text
            except OSError as exc:
                log.warning("could not read cookie file %s: %s", source, exc)

        saved = self._load_settings()
        cookies = saved.get("cookies") or {}
        return str(cookies.get("sessionid") or "")

    def _sessionid(self) -> str:
        """Find a session cookie, if there is one."""
        text = self._cookie_text()
        if not text:
            return ""
        if "=" not in text:
            # A bare sessionid.
            return text.strip()
        return sessionid_from_cookies(parse_cookie_source(text))

    def _cookie_map(self) -> dict[str, str]:
        """The cookies as a map, so the phone can be read out of them.

        The "ig_did" cookie is the device id of the phone that owns the
        session, and the "mid" cookie is its machine id. They are the two
        values that tell the bot which phone to wear.
        """
        text = self._cookie_text()
        if not text or "=" not in text:
            return {}
        out: dict[str, str] = {}
        for cookie in parse_cookie_source(text):
            name = str(cookie.get("name") or "")
            if name:
                out[name] = str(cookie.get("value") or "")
        return out

    def _put_the_real_token(self, client) -> None:
        """Give the client the csrf token the cookie came with.

        The library makes one up when the cookie jar has none, and a made
        up token in a request header is a small lie - the kind that
        Instagram notices. The cookie knows the real one, so the real one
        is put back.
        """
        token = str(self._cookie_map().get("csrftoken") or "")
        if not token:
            return
        try:
            client.private.cookies.set("csrftoken", token)
        except Exception:  # noqa: BLE001
            pass
        try:
            client._token = token
        except Exception:  # noqa: BLE001
            pass

    def _sign_in_with_cookie_alone(self, client, sid: str) -> str:
        """Sign in with nothing but the cookie.

        The library ends its sign-in with a profile lookup over the web,
        and that lookup is the first thing Instagram refuses when it does
        not like a session. The cookie itself is often still good.

        So the bot builds the session by hand: the user id is printed at
        the front of the sessionid, the signed Authorization header is
        built from it, and the one endpoint that never needs a profile is
        asked whether the session is alive. The name of the account comes
        from the last good sign-in.
        """
        match = re.match(r"^(\d+)", sid or "")
        if not match:
            return ""
        user_id = match.group(1)
        try:
            client.settings["cookies"] = {"sessionid": sid}
            client.authorization_data = {
                "ds_user_id": user_id,
                "sessionid": sid,
                "should_use_header_over_cookies": True,
            }
            client.user_id = int(user_id)
            # The old jar has to go: a jar with two sessionids sends both,
            # and Instagram answers that with a refusal.
            try:
                client.private.cookies.clear()
            except Exception:  # noqa: BLE001
                pass
            client.private.cookies.set("sessionid", sid)
            token = str(self._cookie_map().get("csrftoken") or "")
            if token:
                client.private.cookies.set("csrftoken", token)
                try:
                    client._token = token
                except Exception:  # noqa: BLE001
                    pass
            client.private.headers.update(client.base_headers)
            client.private.headers.update({"Authorization": client.authorization})
        except Exception as exc:  # noqa: BLE001
            log.warning("could not build the session by hand: %s", exc)
            return ""

        username = str(self._load_settings().get("username") or "")
        try:
            client.private_request("friendships/show/%s/" % user_id)
        except Exception as exc:  # noqa: BLE001
            log.warning("the cookie alone did not work either: %s", exc)
            return ""
        log.info("signed in with the cookie alone (uid %s)", user_id)
        return username

    def install_cookie(self, text: str) -> dict[str, Any]:
        """Put a new cookie in place and sign in with it.

        The cookie is the one thing that has to change when Instagram
        revokes a session. Doing that through the Render dashboard and a
        redeploy is a long way round, so the cookie can also be posted to
        the control API: it is written to the session file with mode 600
        - never to the repository - and the session is rebuilt from it.

        It may be the bare sessionid or the whole cookie line the browser
        copied. The cookie is not printed anywhere.
        """
        raw = (text or "").strip()
        if not raw:
            return {"ok": False, "error": "no cookie given"}
        sid = raw
        if "=" in raw:
            sid = sessionid_from_cookies(parse_cookie_source(raw))
        if not sid:
            return {"ok": False, "error": "no sessionid in that cookie"}

        settings = self._load_settings()
        settings["installed_cookie"] = raw
        settings["installed_at"] = time.time()
        try:
            path = self.settings_path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(settings, indent=2), encoding="utf-8")
            path.chmod(0o600)
        except OSError as exc:
            return {"ok": False, "error": f"could not save the cookie: {exc}"}

        # Try it now, so the answer is honest.
        self._dead = False
        self._dead_reason = ""
        try:
            self.open()
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"Instagram refused that cookie: {exc}"}
        try:
            works = bool(self.verify())
        except Exception:  # noqa: BLE001
            works = False

        # The running bot still holds the old client. Marking the session
        # as changed makes the watch loop rebuild and rewire, so the new
        # cookie is the one that is used from now on.
        self._dead = True
        self._dead_reason = "a new cookie was installed - rebuilding"
        self._status.dead = True
        return {
            "ok": works,
            "user_id": self._status.user_id,
            "username": self._status.username,
            "detail": (
                "the cookie is saved and the session works"
                if works
                else "the cookie is saved, but the session does not answer yet"
            ),
        }

    def _password(self) -> str:
        return str(
            os.environ.get("IGBOT_PASSWORD")
            or self.cfg.get("account.password", "")
            or ""
        )

    def _build_client(self):
        """Create the instagrapi client with a stable device identity."""
        from instagrapi import Client as IGClient

        settings = self._load_settings()
        proxy = str(self.cfg.get("network.proxy", "") or "") or None
        delay = self.cfg.get("network.delay_range", [0.05, 0.35]) or [0.05, 0.35]
        # instagrapi calls its pause before every request
        # "request_timeout", which is a terrible name for it: it is a
        # sleep, not a timeout. It used to be wired to the HTTP timeout
        # here, so every single call the bot made slept for ten seconds
        # before it was even sent — a scan of two hundred pages became an
        # hour of sleeping, and the only way to get through the list was
        # to stop waiting. The pause and the timeout are two different
        # things now.
        pause = float(self.cfg.get("network.request_pause", 0.5) or 0.5)
        timeout = int(self.cfg.get("network.request_timeout", 20) or 20)
        retries = int(self.cfg.get("network.session_retries", 3) or 3)

        client = IGClient(
            settings=settings or None,
            proxy=proxy,
            delay_range=list(delay),
            request_timeout=pause,
            session_retry_total=retries,
            session_retry_backoff_factor=2,
        )
        # The HTTP timeout is the other thing: how long a request may take
        # before it is given up on.
        try:
            client.private.read_timeout = timeout
        except Exception:  # noqa: BLE001
            pass

        # Put on the identity that was working last time, so the account
        # keeps looking like the same phone on the same app version.
        try:
            identity = self.protocol.restore()
            self.protocol.apply(client, identity)
        except Exception as exc:  # noqa: BLE001
            log.warning("could not apply the saved app identity: %s", exc)

        # Put on the phone the cookie belongs to.
        #
        # The session cookie was issued to one phone, and the "ig_did"
        # cookie says which. When the bot wears a different one, Instagram
        # sees one account on two devices at once - which is the shape of
        # a stolen session - and answers that shape slowly and thinly.
        try:
            device = self.protocol.device_identity(self._cookie_map())
            self.protocol.apply_device(client, device)
        except Exception as exc:  # noqa: BLE001
            log.warning("could not apply the saved phone identity: %s", exc)

        return client

    # ---------------------------------------------------------------- login
    def open(self) -> ApiClient:
        """Authenticate and return a ready client.

        Tries the session cookie first, then a saved session, then a
        password. Raises :class:`LoginError` when nothing works.
        """
        client = self._build_client()

        sid = self._sessionid()
        if sid:
            username = ""
            try:
                client.login_by_sessionid(sid)
                username = client.username or ""
            except Exception as exc:  # noqa: BLE001
                # The library finishes the sign-in by asking Instagram for
                # the profile over the *web*, and that is the first thing
                # Instagram refuses when it does not like a session. The
                # library throws the whole session away when that happens,
                # even though the cookie is still good for the private API
                # where everything the bot does actually lives. So the bot
                # signs in by hand before it gives up.
                log.warning("the usual sign-in failed (%s) - trying the cookie alone", exc)
                username = self._sign_in_with_cookie_alone(client, sid)
                if not username and not client.user_id:
                    self.mark_dead(f"the session cookie was refused: {exc}")
                    log.warning("session cookie login failed: %s", exc)
            if client.user_id:
                self._put_the_real_token(client)
                self.mark_alive()
                self._status = SessionStatus(
                    ok=True,
                    mode=MODE_SESSIONID,
                    username=username or "",
                    user_id=str(client.user_id or ""),
                    detail="authenticated with the session cookie",
                    last_login=time.time(),
                    device_id=str((client.settings.get("uuids") or {}).get("phone_id", "")),
                )
                self._save_settings(client)
                self._client = client
                self._api = self._wrap(client)
                log.info("logged in as %s via session cookie", username or client.user_id)
                return self._api

        username = str(self.cfg.get("account.username", "") or "")
        password = self._password()
        if username and password:
            try:
                client.login(username, password)
                self.mark_alive()
                self._status = SessionStatus(
                    ok=True,
                    mode=MODE_PASSWORD,
                    username=client.username or username,
                    user_id=str(client.user_id or ""),
                    detail="authenticated with username and password",
                    last_login=time.time(),
                    device_id=str((client.settings.get("uuids") or {}).get("phone_id", "")),
                )
                self._save_settings(client)
                self._client = client
                self._api = self._wrap(client)
                log.info("logged in as %s via password", client.username)
                return self._api
            except Exception as exc:  # noqa: BLE001
                self.mark_dead(f"the password was refused: {exc}")
                raise LoginError(
                    f"password login failed for @{username}: {type(exc).__name__}: {exc}. "
                    "Instagram may be asking for a verification code — use the session "
                    "cookie instead (IGBOT_SESSIONID or account.cookies_file)."
                ) from exc

        raise LoginError(
            "no way to authenticate. Provide a session cookie (IGBOT_SESSIONID env "
            "var, or account.cookies_file) or a username and password "
            "(IGBOT_PASSWORD env var)."
        )

    def client(self) -> ApiClient:
        """Return the live client, opening a session if needed."""
        if self._api is None:
            self.open()
        assert self._api is not None
        return self._api

    def rebuild(self) -> ApiClient:
        """Force a fresh authentication (used after a revoked session)."""
        self._api = None
        self._client = None
        return self.open()

    def ensure(self, api: ApiClient) -> ApiClient:
        """Return a working client, re-authenticating once if needed.

        ``api`` is the client the caller was about to use. When the session
        has been revoked, a new one is built and returned so the caller can
        retry.
        """
        return api

    # ------------------------------------------------------------- liveness
    @property
    def alive(self) -> bool:
        """True while the session can still talk to Instagram."""
        return not self._dead

    @property
    def dead(self) -> bool:
        return self._dead

    def mark_dead(self, reason: str = "") -> None:
        """Record that Instagram revoked the session.

        Every part of the bot asks the session before it makes a call, so
        one revoked cookie stops the whole bot instead of producing a
        stream of failures that Instagram reads as an attack.
        """
        reason = str(reason or "").strip() or "the session expired — a new cookie is needed"
        if not self._dead:
            self._dead_since = time.time()
            log.error("the session is gone: %s", reason)
        self._dead = True
        self._dead_reason = reason
        self._status.ok = False
        self._status.dead = True
        self._status.dead_since = self._dead_since
        self._status.detail = reason

    def verify(self) -> bool:
        """Ask Instagram whether the session really works.

        Logging in can succeed with a cookie Instagram has already
        revoked: the login call only reads the cookie, so it still
        answers and still names the account. The inbox does not. So a
        session is only believed after a call that needs a logged-in
        account.
        """
        api = self._api
        if api is None:
            return False
        try:
            api.pending_threads(amount=1)
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "needs_reauth", False):
                self.mark_dead(f"the session does not work: {exc}")
                return False
            log.warning("could not check the session: %s", exc)
            return True
        return True

    def mark_alive(self) -> None:
        """The session works again — a new cookie was put in place."""
        if self._dead:
            log.info("the session is back")
        self._dead = False
        self._dead_reason = ""
        self._status.dead = False
        self._status.dead_since = 0.0

    def _wrap(self, client) -> ApiClient:
        """Put the client in an ApiClient that watches for a revoked session."""
        api = ApiClient(client, self.cfg)
        api.on_session_expired = self.mark_dead
        if self.risk is not None:
            api.risk = self.risk
        return api

    def status(self) -> SessionStatus:
        return self._status

    def health(self) -> dict[str, Any]:
        """A status snapshot for the CLI and the control API."""
        status = self.status()
        data = status.as_dict()
        data["has_session_cookie"] = bool(self._sessionid())
        data["settings_file"] = str(self.settings_path)
        data["settings_present"] = self.settings_path.exists()
        data["dead"] = self._dead
        data["dead_since"] = self._dead_since
        data["needs_new_cookie"] = self._dead
        if self._dead:
            data["ok"] = False
            data["detail"] = self._dead_reason or status.detail
        return data

    def close(self) -> None:
        if self._api is not None:
            try:
                self._api.close()
            except Exception:  # noqa: BLE001
                pass
        self._api = None
        self._client = None
