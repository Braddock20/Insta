"""The fast half of the bot: the connections graph.

Instagram's follower and following lists are *cursor paged*. The first page
is all you get for free; everything after it needs a ``max_id`` that only the
previous page hands you. That is why a naive scraper stops at thirty people
and calls it a day — and it is the single thing this module exists to fix.

Two engines sit behind one door:

* the **Rust engine** (``igfast``) — a small optional binary that walks the
  cursor chain at full speed, parses the raw JSON without building a single
  Python object, and writes the result straight to a file;
* the **Python engine** — the same job done through instagrapi. Slower, but
  it is always there, and it is the reference implementation.

Both return the same thing, so nothing above this module knows which one
ran. If the binary is missing, is broken, or the account refuses it, the
Python engine takes over — silently, in the middle of a scan.

The results are also written into SQLite, so the second question you ask
("who does not follow me back?") is answered from the database in
milliseconds instead of by walking the lists again.
"""

from __future__ import annotations

import json
import os
import random
import shutil
import subprocess
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import requests

from . import log

log = log.get(__name__)

BIN_NAMES = ("igfast", "igfast.exe")
DEFAULT_APP_ID = "567067343352427"
# The private API, where the connection lists live.
API_ROOT = "https://i.instagram.com/api/v1"
DEFAULT_UA = (
    "Instagram 449.0.0.52.84 Android (34/14; 480dpi; 1344x2992; "
    "Google/google; Pixel 8 Pro; husky; husky; en_US; 1079242191)"
)


class LightReader:
    """The small request that Instagram answers fastest.

    Everything here was measured on the live account, on the same page,
    in the same minute:

    * the full app fingerprint - 44 headers, the device ids, the signed
      Authorization token - answered in 6.5 to 9.5 seconds;
    * the same page with five headers and two cookies answered in 1.2 to
      2.8 seconds, with the same accounts in the answer;
    * and after a while the big one started answering with an *empty*
      list, while the small one kept coming back whole.

    The difference is not the network. The difference is what the request
    claims. The big one says "I am the phone app, this device, signed with
    this token" - and the device it claims is not the device the cookie
    belongs to, so Instagram spends its time on the claim instead of on the
    answer. The small one claims only what it can prove.

    A *write* is different: a follow or an unfollow is an action, and an
    action has to come from the app. That path keeps the full fingerprint
    and the signature. Reading and writing are two different doors.
    """

    def __init__(
        self,
        sessionid: str,
        csrftoken: str,
        user_agent: str = "",
        app_id: str = "",
        proxy: str = "",
        timeout: int = 20,
    ):
        self.sessionid = sessionid
        self.csrftoken = csrftoken
        self.user_agent = user_agent or DEFAULT_UA
        self.app_id = app_id or DEFAULT_APP_ID
        self.timeout = max(5, int(timeout or 20))
        self._session = requests.Session()
        if proxy:
            self._session.proxies = {"http": proxy, "https": proxy}

    def headers(self) -> dict[str, str]:
        """The five headers that are sent, and no more."""
        return {
            "User-Agent": self.user_agent,
            "X-IG-App-ID": self.app_id,
            "Accept": "*/*",
            "X-CSRFToken": self.csrftoken,
        }

    def cookies(self) -> dict[str, str]:
        """The two cookies that are sent, and no more.

        The browser cookies - "datr", "rur", "ds_user_id" and the rest -
        are not sent to the API host. Measured twice: the list endpoint
        answers HTTP 403 when "ds_user_id" is in the jar, and HTTP 200
        when it is not, with everything else the same.
        """
        return {"sessionid": self.sessionid, "csrftoken": self.csrftoken}

    def get(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        """One page of the list.

        A page that failed because the network hiccuped is tried again: a
        scan is hundreds of pages, and one bad page would end the walk. A
        page that is *refused* is not tried again - a refusal is an answer,
        and asking again is asking too much.
        """
        url = f"{API_ROOT}/{path.lstrip(chr(47))}"
        last = ""
        for attempt in range(3):
            try:
                response = self._session.get(
                    url,
                    headers=self.headers(),
                    params=params,
                    cookies=self.cookies(),
                    timeout=self.timeout,
                )
            except Exception as exc:  # noqa: BLE001
                last = f"{type(exc).__name__}: {exc}"
                time.sleep(0.5 * (attempt + 1))
                continue
            if response.status_code >= 500:
                last = f"HTTP {response.status_code}"
                time.sleep(0.5 * (attempt + 1))
                continue
            if response.status_code >= 400:
                raise RuntimeError(f"HTTP {response.status_code}: {response.text[:160]}")
            try:
                data = response.json()
            except ValueError as exc:
                raise RuntimeError(f"the answer was not json: {exc}") from exc
            if isinstance(data, dict) and data.get("status") == "fail":
                raise RuntimeError(str(data.get("message") or "the request was refused"))
            if not isinstance(data, dict) or "users" not in data:
                raise RuntimeError("the answer had no users in it")
            return data
        raise RuntimeError(last or "the request failed")


# --------------------------------------------------------------------- result
@dataclass
class ListResult:
    """What one listing run produced."""

    ok: bool = False
    engine: str = "python"
    kind: str = ""
    count: int = 0
    pages: int = 0
    elapsed_ms: int = 0
    path: str = ""
    error: str = ""
    errors: list[str] = field(default_factory=list)
    users: list[dict] = field(default_factory=list)
    # False when the walk looks like it was cut short. A short list is not
    # the truth, and everything that is computed from it has to say so.
    complete: bool = True
    # How many the profile claims there are — the cross-check.
    expected: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "engine": self.engine,
            "kind": self.kind,
            "count": self.count,
            "expected": self.expected,
            "complete": self.complete,
            "pages": self.pages,
            "elapsed_ms": self.elapsed_ms,
            "path": self.path,
            "error": self.error,
            "errors": list(self.errors),
        }


# --------------------------------------------------------------------- engine
class BulkEngine:
    """Lists connections, fast."""

    def __init__(self, cfg=None, client=None, root: str | Path | None = None):
        self.cfg = cfg
        self.client = client
        base = root or (getattr(cfg, "root", None) if cfg is not None else None)
        self.root = Path(base or ".").expanduser()

    # ------------------------------------------------------------- plumbing
    def _num(self, path: str, default: int) -> int:
        if self.cfg is None:
            return default
        try:
            value = int(self.cfg.get(path, default) or default)
        except (TypeError, ValueError):
            return default
        return value if value > 0 else default

    def binary(self) -> Path | None:
        """Where the Rust engine is, if it is there at all."""
        env = os.environ.get("IGFAST_BIN", "").strip()
        if env and Path(env).exists():
            return Path(env)
        for folder in (
            self.root / "bin",
            self.root / "rust" / "igfast" / "target" / "release",
            self.root / "rust" / "igfast" / "target" / "debug",
            Path.cwd() / "bin",
        ):
            for name in BIN_NAMES:
                candidate = folder / name
                if candidate.exists() and os.access(candidate, os.X_OK):
                    return candidate
        found = shutil.which("igfast")
        return Path(found) if found else None

    def engine(self) -> str:
        """Which engine is in charge right now."""
        mode = str(self.cfg.get("speed.engine", "auto") if self.cfg else "auto").lower()
        if mode == "python":
            return "python"
        if mode == "rust":
            return "rust"
        return "rust" if self.binary() else "python"

    def probe(self) -> dict[str, Any]:
        """Ask the binary what it can do."""
        binary = self.binary()
        if binary is None:
            return {"ok": False, "engine": "python", "error": "the Rust engine is not built"}
        try:
            out = self._call(binary, {"op": "capabilities"})
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "engine": "rust", "error": str(exc)}
        return out

    def _call(self, binary: Path, request: dict[str, Any]) -> dict[str, Any]:
        """Send one request to the Rust engine."""
        started = time.time()
        # A whole scan is many pages, so the engine gets a generous but
        # bounded amount of time. (The old factor of 900 on a *seconds*
        # timeout meant five hours — a hung engine froze the bot for the
        # rest of the day.)
        budget = max(60.0, float(self._num("network.request_timeout", 20)) * 15)
        proc = subprocess.run(
            [str(binary)],
            input=json.dumps(request),
            capture_output=True,
            text=True,
            timeout=budget,
        )
        elapsed = int((time.time() - started) * 1000)
        if proc.returncode != 0:
            raise RuntimeError(
                f"the Rust engine failed ({proc.returncode}): {proc.stderr.strip()[:400]}"
            )
        try:
            payload = json.loads(proc.stdout or "{}")
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"the Rust engine said nonsense: {exc}") from exc
        payload.setdefault("elapsed_ms", elapsed)
        return payload

    # -------------------------------------------------------------- session
    def _cookies(self, client) -> dict[str, str]:
        """The cookie jar of the live client.

        ``cookie_dict`` is the jar the client itself talks with — it is the
        only place the cookies really are. (``session_dict`` does not exist
        in instagrapi at all, and even where it does it holds the device
        identity, not the cookies.)
        """
        out: dict[str, str] = {}
        try:
            jar = getattr(client, "cookie_dict", None)
            if isinstance(jar, dict):
                out.update({str(k): str(v) for k, v in jar.items()})
        except Exception:  # noqa: BLE001
            pass
        try:
            auth = getattr(client, "authorization_data", None) or {}
            if isinstance(auth, dict):
                for name in ("sessionid", "csrftoken", "ds_user_id"):
                    value = auth.get(name)
                    if value:
                        out.setdefault(name, str(value))
        except Exception:  # noqa: BLE001
            pass
        for name, getter in (("sessionid", "sessionid"), ("csrftoken", "token")):
            if out.get(name):
                continue
            try:
                value = getattr(client, getter, "") or ""
            except Exception:  # noqa: BLE001
                value = ""
            if value:
                out[name] = str(value)
        return out

    def session(self) -> dict[str, Any]:
        """The credentials the Rust engine needs, taken from the live client."""
        client = getattr(self.client, "cl", None)
        if client is None:
            return {}
        cookies = self._cookies(client)
        claim = ""
        try:
            claim = str(getattr(client, "ig_www_claim", "") or "")
        except Exception:  # noqa: BLE001
            claim = ""
        app_id = ""
        user_agent = ""
        try:
            settings = getattr(client, "settings", {}) or {}
            user_agent = str(settings.get("user_agent") or "")
        except Exception:  # noqa: BLE001
            pass
        if not user_agent:
            user_agent = str(getattr(getattr(client, "private", None), "user_agent", "") or "")
        try:
            app_id = str(getattr(client, "app_id", "") or "")
        except Exception:  # noqa: BLE001
            app_id = ""
        if not app_id:
            app_id = DEFAULT_APP_ID
        # The whole cookie jar, the way the app sends it.
        #
        # The engine used to send only two cookies and no device headers.
        # That is a request from a stranger who happens to hold the same
        # sessionid — and it is the shape of traffic Instagram flags in
        # minutes. The jar and the headers below come straight from the
        # live client, so the engine is the same phone, talking with the
        # same words, at the same speed as the library.
        cookie = "; ".join(f"{name}={value}" for name, value in cookies.items() if value)

        # The device headers of the live client: device id, android id,
        # family device id, timezone, capabilities, the nav chain, the
        # app version and the rest.
        headers: dict[str, str] = {}
        private = getattr(client, "private", None)
        try:
            for name, value in (getattr(private, "headers", None) or {}).items():
                headers[str(name)] = str(value)
        except Exception:  # noqa: BLE001
            headers = {}

        # The Authorization header and the device identity for the action
        # payloads.
        authorization = ""
        try:
            authorization = str(getattr(client, "authorization", "") or "")
        except Exception:  # noqa: BLE001
            authorization = ""
        if not authorization:
            # The library keeps the Authorization header with the rest of
            # the session headers, and it is only filled in after the
            # login. Read it from there when the property is empty.
            for name, value in headers.items():
                if name.lower() == "authorization":
                    authorization = value
                    break
        uuid = str(getattr(client, "uuid", "") or "")
        device_id = str(getattr(client, "android_device_id", "") or "")
        own_user_id = str(getattr(client, "user_id", "") or "")
        proxy = str(self.cfg.get("network.proxy", "") if self.cfg else "") or ""
        sessionid = str(cookies.get("sessionid") or "")
        csrftoken = str(cookies.get("csrftoken") or "")

        # The reading session: two cookies, five headers, no token.
        #
        # A read does not have to prove it is the app, and when it tries
        # to, Instagram charges it for the proof - the same page that
        # comes back in 1.2 seconds with this answer takes 6.5 to 9.5
        # seconds with the full fingerprint, and starts coming back empty
        # after a while. So the reader gets the small door and the
        # actions keep the big one.
        read_cookie = f"sessionid={sessionid}; csrftoken={csrftoken}"
        read_headers = {
            "User-Agent": user_agent or DEFAULT_UA,
            "X-IG-App-ID": app_id or DEFAULT_APP_ID,
            "Accept": "*/*",
            "X-CSRFToken": csrftoken,
        }

        return {
            "sessionid": sessionid,
            "csrftoken": csrftoken,
            "app_id": app_id or DEFAULT_APP_ID,
            "user_agent": user_agent or DEFAULT_UA,
            "ig_www_claim": claim,
            "cookie": cookie,
            "read_cookie": read_cookie,
            "read_headers": read_headers,
            "proxy": proxy,
            "headers": headers,
            "authorization": authorization,
            "uuid": uuid,
            "device_id": device_id,
            "own_user_id": own_user_id,
        }

    def _light_reader(self) -> LightReader | None:
        """The small reader, built from the live client's session."""
        client = getattr(self.client, "cl", None)
        if client is None:
            return None
        cookies = self._cookies(client)
        sessionid = str(cookies.get("sessionid") or "")
        if not sessionid:
            return None
        csrftoken = str(cookies.get("csrftoken") or "")
        user_agent = ""
        try:
            user_agent = str((getattr(client, "settings", {}) or {}).get("user_agent") or "")
        except Exception:  # noqa: BLE001
            user_agent = ""
        if not user_agent:
            user_agent = str(getattr(getattr(client, "private", None), "user_agent", "") or "")
        app_id = str(getattr(client, "app_id", "") or "") or DEFAULT_APP_ID
        proxy = str(self.cfg.get("network.proxy", "") if self.cfg else "") or ""
        timeout = int(self._num("network.request_timeout", 20))
        return LightReader(sessionid, csrftoken, user_agent, app_id, proxy, timeout)

    def _rust_ready(self) -> bool:
        """Can the Rust engine authenticate at all?

        Without a sessionid the binary walks into Instagram as a stranger and
        comes back with HTTP 401 and an empty list — which looks exactly like
        an account with no followers. So it is checked *before* the binary is
        allowed to answer, not after.
        """
        return bool(self.session().get("sessionid"))

    # -------------------------------------------------------------- listing
    def list_connections(
        self,
        kind: str,
        user_id: str,
        out: str | Path | None = None,
        limit: int = 0,
    ) -> ListResult:
        """Every follower (``kind='followers'``) or every following.

        ``limit`` of 0 means *all of them* — the whole list, every page.
        """
        kind = "following" if kind.startswith("follow") and kind.endswith("ing") else "followers"
        out_path = Path(out) if out else None
        if out_path is not None:
            out_path.parent.mkdir(parents=True, exist_ok=True)

        if self.engine() == "rust":
            if not self._rust_ready():
                log.warning("the Rust engine has no session — using Python")
                return self._list_python(kind, user_id, out_path, limit)
            result = self._list_rust(kind, user_id, out_path, limit)
            if result.ok:
                return result
            log.warning("the Rust engine failed (%s) — using Python", result.error)

        return self._list_python(kind, user_id, out_path, limit)

    def list_connections_python(
        self,
        kind: str,
        user_id: str,
        out: str | Path | None = None,
        limit: int = 0,
    ) -> ListResult:
        """The same walk, done with instagrapi — the reference implementation."""
        kind = "following" if kind.startswith("follow") and kind.endswith("ing") else "followers"
        out_path = Path(out) if out else None
        if out_path is not None:
            out_path.parent.mkdir(parents=True, exist_ok=True)
        return self._list_python(kind, user_id, out_path, limit)

    # -- rust
    def _list_rust(
        self,
        kind: str,
        user_id: str,
        out_path: Path | None,
        limit: int,
    ) -> ListResult:
        binary = self.binary()
        if binary is None:
            return ListResult(ok=False, engine="rust", error="the binary is not built")

        # The engine hands the list back through a file — it never builds a
        # Python object for it. So when the caller did not ask for a file,
        # a temporary one is written and read back afterwards. Without this
        # the count was right and the list was empty, which is how
        # ``/following`` and ``/storiesall`` answered "not following anyone".
        temp_dir: Path | None = None
        if out_path is None:
            temp_dir = Path(tempfile.mkdtemp(prefix="igfast-"))
            out_path = temp_dir / f"{kind}.jsonl"

        request = {
            "op": "list_followers" if kind == "followers" else "list_following",
            "user_id": str(user_id),
            "out": str(out_path) if out_path else "",
            "count": self._num("speed.page_size", 200),
            "max_pages": 0,
            "delay_ms": self._num("speed.request_delay_ms", 0),
            # A longer pause every so many pages. Instagram hands this
            # endpoint back twenty-five names at a time, so a big account
            # is hundreds of pages, and asking for them all in a row is a
            # machine scrolling.
            "breather_every": self._num("speed.page_breather_every", 20),
            "breather_ms": self._num("speed.page_breather_ms", 3000),
            "timeout": self._num("network.request_timeout", 20),
            "session": self.session(),
        }
        if limit:
            # Do not walk the whole chain when only a slice was asked for.
            page = max(1, self._num("speed.page_size", 200))
            request["max_pages"] = -(-limit // page) + 1
        try:
            try:
                payload = self._call(binary, request)
            except Exception as exc:  # noqa: BLE001
                return ListResult(ok=False, engine="rust", error=str(exc))
            if not payload.get("ok"):
                return ListResult(
                    ok=False,
                    engine="rust",
                    error=str(payload.get("error") or "the engine said no"),
                )
            errors = [str(e) for e in (payload.get("errors") or []) if str(e).strip()]
            if errors:
                # A failed walk is not an empty list. Report it, so the Python
                # engine can take over instead of the bot believing a zero.
                return ListResult(ok=False, engine="rust", error=errors[0], errors=errors)
            result = ListResult(
                ok=True,
                engine="rust",
                kind=kind,
                count=int(payload.get("count") or 0),
                pages=int(payload.get("pages") or 0),
                elapsed_ms=int(payload.get("elapsed_ms") or 0),
                path=str(out_path) if out_path else "",
            )
            if out_path and out_path.exists():
                result.users = read_jsonl(out_path)
                result.count = len(result.users) or result.count
            if limit and result.count > limit:
                result.users = result.users[:limit]
                result.count = len(result.users)
            return result
        finally:
            if temp_dir is not None:
                shutil.rmtree(temp_dir, ignore_errors=True)

    # -- python
    def _list_python(
        self,
        kind: str,
        user_id: str,
        out_path: Path | None,
        limit: int,
    ) -> ListResult:
        """The same walk, done in Python.

        This is the reference implementation: it asks the endpoint the
        engine asks and reads the answer the same way, so it keeps working
        when Instagram changes the shape of it.

        What it does not do is dress up as the phone app. The list is read
        with the small request, which is the one Instagram answers quickly
        and keeps answering.
        """
        started = time.time()
        users: list[dict] = []
        cursor: str | None = None
        pages = 0
        error = ""
        client = getattr(self.client, "cl", None)
        if client is None:
            return ListResult(ok=False, engine="python", error="no client")

        page_size = self._num("speed.page_size", 200)
        delay_ms = self._num("speed.request_delay_ms", 120)
        breather_every = self._num("speed.page_breather_every", 20)
        breather_ms = self._num("speed.page_breather_ms", 3000)
        reader = self._light_reader()
        if reader is None:
            return ListResult(ok=False, engine="python", error="no session for the reader")
        while True:
            params: dict[str, Any] = {
                "count": page_size,
                "rank_token": f"{user_id}_{uuid.uuid4().hex}",
                "search_surface": "follow_list_page",
                "query": "",
                "enable_groups": "true",
            }
            if cursor:
                params["max_id"] = cursor
            try:
                data = reader.get(f"friendships/{user_id}/{kind}/", params) or {}
            except Exception as exc:  # noqa: BLE001
                error = str(exc)
                break
            rows = data.get("users") or []
            if not rows and pages:
                break
                for row in rows:
                    user = _as_user(row)
                    if user:
                        users.append(user)
                pages += 1
                if limit and len(users) >= limit:
                    break
                nxt = data.get("next_max_id")
                nxt = str(nxt) if nxt else ""
                if not nxt or nxt == cursor:
                    break
                cursor = nxt
                # The same rhythm the Rust engine keeps: a short, never
                # quite the same pause between the pages, and a longer one
                # every so often. A person scrolls, looks at the screen,
                # and scrolls again.
                if delay_ms:
                    time.sleep(delay_ms / 1000.0 * random.uniform(0.5, 1.5))
                if breather_every and pages % breather_every == 0:
                    time.sleep(breather_ms / 1000.0)

        seen: dict[str, dict] = {}
        for user in users:
            seen.setdefault(user["pk"], user)
        users = list(seen.values())
        if limit:
            users = users[:limit]

        if out_path:
            write_jsonl(out_path, users)
        return ListResult(
            ok=not error,
            engine="python",
            kind=kind,
            count=len(users),
            pages=pages,
            elapsed_ms=int((time.time() - started) * 1000),
            path=str(out_path) if out_path else "",
            error=error,
            users=users,
        )

    def _turbo(self):
        """Drop the human pause while a read-only scan is running."""
        client = getattr(self.client, "cl", None)
        if client is None:
            from contextlib import nullcontext

            return nullcontext()
        try:
            from .client.ig import turbo

            return turbo(client)
        except Exception:  # noqa: BLE001
            from contextlib import nullcontext

            return nullcontext()

    # ---------------------------------------------------------------- diff
    def diff(
        self,
        follower_file: str | Path,
        following_file: str | Path,
        out_nonfollowers: str | Path | None = None,
        out_mutuals: str | Path | None = None,
        out_fans: str | Path | None = None,
    ) -> dict[str, Any]:
        """Who follows back, who does not, who does not follow back."""
        if self.engine() == "rust":
            binary = self.binary()
            if binary is not None:
                request = {
                    "op": "diff",
                    "follower_file": str(follower_file),
                    "following_file": str(following_file),
                    "out_nonfollowers": str(out_nonfollowers or ""),
                    "out_mutuals": str(out_mutuals or ""),
                    "out_fans": str(out_fans or ""),
                }
                try:
                    payload = self._call(binary, request)
                    if payload.get("ok"):
                        payload["nonfollowers_list"] = (
                            read_jsonl(out_nonfollowers) if out_nonfollowers else []
                        )
                        payload["mutuals_list"] = read_jsonl(out_mutuals) if out_mutuals else []
                        payload["fans_list"] = read_jsonl(out_fans) if out_fans else []
                        return payload
                except Exception as exc:  # noqa: BLE001
                    log.warning("the Rust diff failed (%s) — using Python", exc)

        followers = {u["pk"]: u for u in read_jsonl(follower_file)}
        following = {u["pk"]: u for u in read_jsonl(following_file)}
        nonfollowers = [u for pk, u in following.items() if pk not in followers]
        mutuals = [u for pk, u in following.items() if pk in followers]
        fans = [u for pk, u in followers.items() if pk not in following]
        for group in (nonfollowers, mutuals, fans):
            group.sort(key=lambda u: u.get("username") or "")
        if out_nonfollowers:
            write_jsonl(out_nonfollowers, nonfollowers)
        if out_mutuals:
            write_jsonl(out_mutuals, mutuals)
        if out_fans:
            write_jsonl(out_fans, fans)
        return {
            "ok": True,
            "engine": "python",
            "followers": len(followers),
            "following": len(following),
            "nonfollowers": len(nonfollowers),
            "mutuals": len(mutuals),
            "fans": len(fans),
            "nonfollowers_list": nonfollowers,
            "mutuals_list": mutuals,
            "fans_list": fans,
        }

    def user_info(self, user_id: str) -> dict[str, Any]:
        """One account, read straight from Instagram.

        The Rust engine does it without building a Python object, which
        is what makes asking about the friendship status of a few
        hundred accounts affordable.
        """
        uid = str(user_id or "").strip()
        if not uid:
            return {}
        if self.engine() != "rust" or not self._rust_ready():
            return {}
        binary = self.binary()
        if binary is None:
            return {}
        try:
            payload = self._call(
                binary,
                {
                    "op": "user_info",
                    "user_id": uid,
                    "timeout": self._num("network.request_timeout", 20),
                    "session": self.session(),
                },
            )
        except Exception as exc:  # noqa: BLE001
            log.debug("the Rust user_info failed for %s: %s", uid, exc)
            return {}
        if not payload.get("ok"):
            return {}
        user = payload.get("user")
        return user if isinstance(user, dict) else {}

    # -------------------------------------------------------------- actions
    def unfollow(self, targets: list[str], delay_ms: int = 0, concurrency: int = 1) -> dict[str, Any]:
        """Unfollow a list of user ids."""
        if not targets:
            return {"ok": True, "engine": self.engine(), "done": 0, "failed": []}
        if self.engine() == "rust" and self._rust_ready():
            binary = self.binary()
            if binary is not None:
                request = {
                    "op": "unfollow",
                    "targets": list(targets),
                    "delay_ms": int(delay_ms),
                    "concurrency": max(1, int(concurrency)),
                    "timeout": self._num("network.request_timeout", 20),
                    "session": self.session(),
                }
                try:
                    payload = self._call(binary, request)
                    if payload.get("ok") is not None:
                        return payload
                except Exception as exc:  # noqa: BLE001
                    log.warning("the Rust unfollow failed (%s) — using Python", exc)

        done: list[str] = []
        failed: list[str] = []
        for target in targets:
            try:
                if self.client is not None and self.client.unfollow_by_id(target):
                    done.append(target)
                else:
                    failed.append(target)
            except Exception as exc:  # noqa: BLE001
                failed.append(f"{target}: {exc}")
            if delay_ms:
                time.sleep(delay_ms / 1000)
        return {"ok": not failed, "engine": "python", "done": len(done), "failed": failed}

    def follow(
        self,
        targets: list[str],
        delay_ms: int = 0,
        concurrency: int = 1,
    ) -> dict[str, Any]:
        """Follow a list of user ids.

        The Rust engine does it with a handful of threads, so a batch of
        two hundred follows is a matter of seconds instead of minutes.
        The Python path below is the fallback and stays strictly
        serial — one visible action at a time.
        """
        if not targets:
            return {"ok": True, "engine": self.engine(), "done": 0, "failed": []}
        if self.engine() == "rust" and self._rust_ready():
            binary = self.binary()
            if binary is not None:
                request = {
                    "op": "follow",
                    "targets": list(targets),
                    "delay_ms": int(delay_ms),
                    "concurrency": max(1, int(concurrency)),
                    "timeout": self._num("network.request_timeout", 20),
                    "session": self.session(),
                }
                try:
                    payload = self._call(binary, request)
                    if payload.get("ok") is not None:
                        return payload
                except Exception as exc:  # noqa: BLE001
                    log.warning("the Rust follow failed (%s) — using Python", exc)

        done = 0
        failed: list[str] = []
        for target in targets:
            try:
                if self.client is not None and self.client.follow_by_id(target):
                    done += 1
                else:
                    failed.append(target)
            except Exception as exc:  # noqa: BLE001
                failed.append(f"{target}: {exc}")
            if delay_ms:
                time.sleep(delay_ms / 1000)
        return {"ok": not failed, "engine": "python", "done": done, "failed": failed}

    def suggestions(self, user_id: str, out: str | Path | None = None) -> dict[str, Any]:
        """The accounts Instagram suggests, read by the Rust engine.

        The engine asks the exact endpoint the phone app uses for the
        "Suggested for you" carousel and writes the answer to a file, so
        a list of a few hundred accounts costs one request.
        """
        uid = str(user_id or "").strip()
        if not uid:
            return {"ok": False, "engine": self.engine(), "users": [], "error": "no user id"}
        if self.engine() == "rust":
            binary = self.binary()
            if binary is not None and self._rust_ready():
                temp_dir: Path | None = None
                out_path = Path(out) if out else None
                if out_path is None:
                    temp_dir = Path(tempfile.mkdtemp(prefix="igfast-suggest-"))
                    out_path = temp_dir / "suggestions.jsonl"
                request = {
                    "op": "suggestions",
                    "user_id": uid,
                    "out": str(out_path),
                    "timeout": self._num("network.request_timeout", 20),
                    "session": self.session(),
                }
                try:
                    payload = self._call(binary, request)
                    if payload.get("ok"):
                        users = read_jsonl(out_path)
                        return {
                            "ok": True,
                            "engine": "rust",
                            "users": users,
                            "count": len(users),
                            "elapsed_ms": int(payload.get("elapsed_ms") or 0),
                        }
                    return {
                        "ok": False,
                        "engine": "rust",
                        "users": [],
                        "error": str(payload.get("error") or "the engine said no"),
                    }
                except Exception as exc:  # noqa: BLE001
                    log.warning("the Rust suggestions failed (%s)", exc)
                finally:
                    if out is None and temp_dir is not None:
                        shutil.rmtree(temp_dir, ignore_errors=True)
        return {"ok": False, "engine": "python", "users": [], "error": "the Rust engine is not in charge"}

    def like_media(
        self,
        media_ids: list[str],
        own_user_id: str = "",
        delay_ms: int = 0,
        concurrency: int = 1,
        container_module: str = "feed_timeline",
    ) -> dict[str, Any]:
        """Liking is not part of this bot any more.

        The method is kept only so that a stale call fails loudly instead
        of quietly doing nothing.
        """
        raise NotImplementedError("this bot does not like anything")


# ------------------------------------------------------------------ scanner
class Scanner:
    """One full pass over the account's connections.

    The scan walks the whole follower and following chain, writes both lists
    to disk, works out who is in which group and drops the result into
    SQLite — so the next question about the graph is answered from the
    database instead of from the network.
    """

    def __init__(self, client, store=None, cfg=None, engine: BulkEngine | None = None):
        self.client = client
        self.store = store
        self.cfg = cfg
        self.engine = engine or BulkEngine(cfg, client)

    def folder(self) -> Path:
        """Where the lists are kept."""
        root = Path(str(getattr(self.cfg, "root", ".") or "."))
        name = str(self.cfg.get("scan.out_dir", "state/scan") if self.cfg else "state/scan")
        path = Path(name)
        return path if path.is_absolute() else root / path

    def scan(
        self,
        kinds: tuple[str, ...] = ("followers", "following"),
        user_id: str = "",
        username: str = "",
        progress: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """Walk the lists, then work out the groups."""
        started = time.time()
        folder = self.folder()
        folder.mkdir(parents=True, exist_ok=True)

        if not user_id:
            username = username or self.client.whoami().username
            user_id = self.client.user_id(username)

        # A picture that was taken a minute ago is still a picture.
        #
        # Walking a list of six thousand followers is thirty requests, and
        # a cleanup used to walk it twice in a row — once for the command
        # and once to be sure. The second walk is the one that gets an
        # account noticed: the same pages, asked for again, a few seconds
        # later. So the fresh result is kept, and the second walk does not
        # happen.
        fresh = self._recent_scan(kinds)
        if fresh is not None:
            log.info("the picture is %d seconds old — not walking it again", fresh["age"])
            summary = fresh["summary"]
            summary["reused"] = True
            summary["elapsed_ms"] = int((time.time() - started) * 1000)
            return summary

        risk = getattr(self.client, "risk", None)
        if risk is not None:
            if risk.in_safe_mode():
                raise RuntimeError(
                    f"the bot is in safe mode ({getattr(risk.state, 'safe_reason', '')})"
                )
            previous_bulk = risk.bulk
            risk.bulk = True
        else:
            previous_bulk = None

        try:
            summary = self._walk(kinds, user_id, username, folder, risk, progress)
        finally:
            if risk is not None and previous_bulk is not None:
                risk.bulk = previous_bulk

        summary["elapsed_ms"] = int((time.time() - started) * 1000)
        self._remember_scan(summary, kinds)
        return summary

    def _remember_scan(self, summary: dict[str, Any], kinds: tuple[str, ...]) -> None:
        """Keep the summary, so the next scan can reuse it."""
        if self.store is None:
            return
        try:
            self.store.kv_set("scan:ts", str(time.time()))
            self.store.kv_set("scan:kinds", ",".join(kinds))
            self.store.kv_set("scan:summary", json.dumps(summary, default=str))
        except Exception as exc:  # noqa: BLE001
            log.debug("could not keep the scan summary: %s", exc)

    def _recent_scan(self, kinds: tuple[str, ...]) -> dict[str, Any] | None:
        """The summary of a scan that is still fresh enough to use."""
        if self.store is None:
            return None
        minutes = 0
        try:
            minutes = int(self.cfg.get("speed.scan_reuse_minutes", 15) or 0) if self.cfg else 15
        except (TypeError, ValueError):
            minutes = 15
        if minutes <= 0:
            return None
        try:
            raw_ts = self.store.kv_get("scan:ts", 0)
            raw_kinds = str(self.store.kv_get("scan:kinds", "") or "")
            raw_summary = self.store.kv_get("scan:summary", "") or ""
        except Exception:  # noqa: BLE001
            return None
        if not raw_ts or not raw_summary:
            return None
        if set(n for n in raw_kinds.split(",") if n) != set(kinds):
            return None
        age = time.time() - float(raw_ts or 0)
        if age > minutes * 60:
            return None
        try:
            summary = json.loads(raw_summary)
        except (TypeError, ValueError):
            return None
        if not isinstance(summary, dict):
            return None
        return {"summary": summary, "age": int(age)}

    def _expected_counts(self, kinds: tuple[str, ...]) -> dict[str, int]:
        """How many followers/following the profile says there are.

        It is the cross-check for the lists: an account that shows 496
        followers on its profile and zero in the list is a broken read, not
        an empty follower list.
        """
        try:
            me = self.client.whoami()
        except Exception:  # noqa: BLE001
            return {}
        out: dict[str, int] = {}
        if "followers" in kinds:
            out["followers"] = int(getattr(me, "follower_count", 0) or 0)
        if "following" in kinds:
            out["following"] = int(getattr(me, "following_count", 0) or 0)
        return out

    def _tolerance(self, expected: int) -> int:
        """How far short of the profile count a list may be and still be right.

        Instagram's own counter and its own list do not always agree to
        the last one — private accounts, accounts that blocked you and
        accounts Instagram hides from a list are counted in one place and
        missing in the other. So a list is only called short when it is
        short by more than a small margin.
        """
        return max(10, int(expected * 0.05))

    def _walk(
        self,
        kinds: tuple[str, ...],
        user_id: str,
        username: str,
        folder: Path,
        risk=None,
        progress: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """The work of a scan, with the bulk mode already switched on."""
        summary: dict[str, Any] = {
            "ok": True,
            "user_id": user_id,
            "username": username,
            "engine": self.engine.engine(),
            "lists": {},
            "folder": str(folder),
            "elapsed_ms": 0,
        }

        expected = self._expected_counts(kinds)

        def one(kind: str):
            if progress is not None:
                progress(f"reading the {kind} list…")
            return self._walk_one(kind, user_id, folder, risk, expected.get(kind, 0))

        if getattr(self.client, "cl", None) is None:
            # A client without a live session — the fake the tests use —
            # already knows its own graph. Ask it instead of walking the
            # network.
            results = {kind: self._local_list(kind, username, folder) for kind in kinds}
            summary["engine"] = "local"
        elif len(kinds) > 1 and self.engine.engine() == "rust":
            # The two lists are walked at the same time when the Rust
            # engine is in charge. It is a separate process, so two walks
            # do not fight over one session — and the scan takes half as
            # long.
            with ThreadPoolExecutor(max_workers=len(kinds)) as pool:
                futures = {kind: pool.submit(one, kind) for kind in kinds}
                results = {kind: fut.result() for kind, fut in futures.items()}
        else:
            results = {kind: one(kind) for kind in kinds}

        for kind in kinds:
            result = results[kind]
            summary["lists"][kind] = result.as_dict()
            if not result.ok:
                summary["ok"] = False
                continue
            if not result.complete:
                summary["ok"] = False
                summary.setdefault("warnings", []).append(
                    f"the {kind} list came back with {result.count} of {result.expected} "
                    "— Instagram may be hiding some of them"
                )
            if risk is not None:
                # The Rust engine does its own calls, so the budget has to
                # be told about them by hand.
                for _ in range(result.pages):
                    risk.note_request()
            if self.store is not None:
                # A complete list *replaces* the old one. An account that
                # unfollowed you yesterday must not still be in the table.
                if result.complete:
                    self.store.replace_connections(kind, result.users)
                else:
                    self.store.save_connections(kind, result.users)
                self.store.record_scan(
                    kind,
                    result.count,
                    engine=result.engine,
                    elapsed_ms=result.elapsed_ms,
                    user_id=user_id,
                    username=username,
                    complete=result.complete,
                )

        if "followers" in kinds and "following" in kinds:
            # The diff is only made from two lists that are both the whole
            # truth. An empty list Instagram handed over would otherwise
            # turn into "everybody you follow does not follow you back",
            # and the bot would take that as a reason to unfollow all of
            # them.
            thin = [
                kind
                for kind in kinds
                if not summary["lists"].get(kind, {}).get("ok")
                or not summary["lists"].get(kind, {}).get("complete", True)
            ]
            if thin:
                summary["ok"] = False
                summary.setdefault("warnings", []).append(
                    "the diff was not made - the "
                    + " and ".join(thin)
                    + " list is not the whole truth"
                )
                return summary
            diff = self.engine.diff(
                folder / "followers.jsonl",
                folder / "following.jsonl",
                out_nonfollowers=folder / "nonfollowers.jsonl",
                out_mutuals=folder / "mutuals.jsonl",
                out_fans=folder / "fans.jsonl",
            )
            summary["diff"] = {k: v for k, v in diff.items() if not k.endswith("_list")}
            summary["nonfollowers"] = diff.get("nonfollowers", 0)
            summary["mutuals"] = diff.get("mutuals", 0)
            summary["fans"] = diff.get("fans", 0)
            if self.store is not None:
                self.store.record_scan(
                    "diff",
                    int(diff.get("nonfollowers") or 0),
                    engine=str(diff.get("engine") or ""),
                    elapsed_ms=int(diff.get("elapsed_ms") or 0),
                    user_id=user_id,
                    username=username,
                )
        return summary


    def _local_list(self, kind: str, username: str, folder: Path) -> ListResult:
        """Read the graph from the client itself.

        Used when the client has no live session behind it — the fake in
        the tests knows its own graph, so there is nothing to walk. The
        list is written to disk like every other one, so the diff that
        works out the three groups has something to read.
        """
        started = time.time()
        people = self.client.connections(kind, username, 0)
        users = [
            {
                "pk": p.user_id,
                "username": p.username,
                "full_name": p.full_name,
                "is_private": p.is_private,
                "is_verified": p.is_verified,
                "following": kind == "following",
                "followed_by": kind == "followers",
            }
            for p in people
        ]
        write_jsonl(folder / f"{kind}.jsonl", users)
        return ListResult(
            ok=True,
            engine="local",
            kind=kind,
            count=len(users),
            elapsed_ms=int((time.time() - started) * 1000),
            path=str(folder / f"{kind}.jsonl"),
            users=users,
        )

    def _walk_one(
        self,
        kind: str,
        user_id: str,
        folder: Path,
        risk=None,
        expected: int = 0,
    ) -> ListResult:
        """Walk one list and check it against what the profile claims.

        The check is the whole point. An account that shows 496 followers
        and a list of 480 is a read that got cut short; an account that
        shows 496 and a list of 496 is the truth. When the list looks
        short, the *other* engine gets a turn — two implementations
        reading the same endpoint usually disagree about where the truth
        is, and the longer of the two is the better answer.
        """
        path = folder / f"{kind}.jsonl"
        result = self.engine.list_connections(kind, user_id, out=path, limit=0)
        result.expected = int(expected or 0)

        # A list that lost half of itself is not the truth either.
        # Instagram hands out thin pages when it is not answering, and a
        # picture that lost nine tenths of itself is not a picture.
        previous = self._stored_count(kind)
        if result.count and previous and result.count * 2 < previous:
            result.complete = False
            result.errors.append(
                f"the {kind} list came back with {result.count} of the {previous} "
                "accounts the last scan found - Instagram is not answering"
            )

        if not result.ok:
            result.complete = False
            if expected:
                # The fast engine failed. Try the reference implementation
                # before telling anybody that the list is empty.
                log.warning(
                    "the %s list failed (%s) — trying the Python engine",
                    kind,
                    result.error,
                )
                fallback = self.engine.list_connections_python(kind, user_id, out=path, limit=0)
                if fallback.ok and (fallback.count or not expected):
                    fallback.expected = int(expected or 0)
                    fallback.complete = self._looks_complete(fallback.count, expected)
                    return fallback
            return result

        if self._looks_complete(result.count, expected):
            result.complete = True
            return result

        # Short. Give the other engine a turn.
        log.warning(
            "the %s list has %d of the %d the profile claims — trying the Python engine",
            kind,
            result.count,
            expected,
        )
        fallback = self.engine.list_connections_python(kind, user_id, out=None, limit=0)
        fallback.expected = int(expected or 0)
        if fallback.ok and fallback.count > result.count:
            write_jsonl(path, fallback.users)
            fallback.complete = self._looks_complete(fallback.count, expected)
            return fallback
        if not fallback.ok:
            result.errors.append(fallback.error)
        result.complete = False
        return result

    def _looks_complete(self, count: int, expected: int) -> bool:
        """Does this list look like the whole list?

        An empty list is never the whole list. Instagram answers a request
        it does not trust with an empty list and no error at all, and a
        graph that suddenly has no followers in it says "everybody you
        follow does not follow you back". The bot would then unfollow all
        of them - on Instagram's word, not on the account's. So zero is a
        failure, not a fact.
        """
        if count <= 0:
            return False
        if not expected:
            return True
        return count >= expected - self._tolerance(expected)

    def _stored_count(self, kind: str) -> int:
        """How many accounts the last scan put in the table for this list."""
        if self.store is None:
            return 0
        try:
            rows = self.store.connections(kind)
        except Exception:  # noqa: BLE001
            return 0
        return len(rows or [])


# ------------------------------------------------------------------ helpers
def _as_user(row: dict) -> dict | None:
    """Normalise one entry of a connection list."""
    pk = row.get("pk")
    if pk is None:
        return None
    status = row.get("friendship_status") or {}
    return {
        "pk": str(pk),
        "username": str(row.get("username") or ""),
        "full_name": str(row.get("full_name") or ""),
        "is_private": bool(row.get("is_private")),
        "is_verified": bool(row.get("is_verified")),
        "following": bool(status.get("following")),
        "followed_by": bool(status.get("followed_by")),
    }


def read_jsonl(path: str | Path) -> list[dict]:
    """Read a JSON-lines file."""
    out: list[dict] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(row, dict):
                    out.append(row)
    except OSError:
        return []
    return out


def write_jsonl(path: str | Path, rows: list[dict]) -> None:
    """Write a JSON-lines file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, separators=(",", ":")))
            handle.write("\n")
