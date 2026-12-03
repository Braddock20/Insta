"""Instagram's web GraphQL — the unofficial way to press Accept.

The mobile API has no endpoint for accepting a collaboration invitation,
and the official Graph API needs a Facebook Page and a token that a
personal account does not have. The web client has neither requirement:
it runs on the same session cookie the bot already keeps.

How the web client works, and how this module copies it:

* every Relay operation is registered in a JavaScript bundle as
  __d("Name_instagramRelayOperation",[],(function(a,b,c,d,e,f){
  e.exports="9310670392322965"}),null)
  — so the operation name and its doc id can be *read out of the page*;
* a call is a form POST to www/graphql/query with doc_id, variables,
  fb_dtsg, lsd, the friendly name and a RelayModern caller class, and the
  X-FB-Friendly-Name and X-FB-LSD headers;
* fb_dtsg and lsd come from the page HTML, and the bundles are fetched
  without cookies.

The doc ids are cached for a day, because they only change when Instagram
ships a new build.

Nothing here guesses. An operation that cannot be found is reported, not
invented, and the variables are a template the operator fills in — the
probe tool (tools/probe_collab.py) records a real request so the template
can be pinned against what Instagram actually sends.
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from . import log
from .cookies import cookie_header_from_cookies, parse_cookie_source, read_cookie_source

log = log.get(__name__)

WEB_HOST = "https://www.instagram.com"
GRAPHQL_URL = WEB_HOST + "/graphql/query/"
INBOX_URL = WEB_HOST + "/direct/inbox/"

# The web app id and the ASBD id. Both are read out of the page when it
# can be reached, and these are the values it uses otherwise.
DEFAULT_APP_ID = "936619743392459"
DEFAULT_ASBD_ID = "359341"

# How long a discovered doc id is trusted.
DOC_ID_TTL = 24 * 3600

_OPERATION_RE = re.compile(r'__d\(\s*"([A-Za-z0-9_]+)_instagramRelayOperation"')
_DOC_ID_RE = re.compile(r'exports\s*=\s*"(\d+)"')
_SCRIPT_RE = re.compile(r'<script[^>]+src="([^"]+)"')
_DTSG_RE = re.compile(r'"DTSGInitialData",\s*\[\],\s*\{\s*"token":\s*"([^"]+)"')
_LSD_RE = re.compile(r'"LSD",\s*\[\],\s*\{\s*"token":\s*"([^"]+)"')
_APP_ID_RE = re.compile(r'"X-IG-App-ID"\s*,\s*\[\]\s*,\s*\{[^}]*?"value":\s*"(\d+)"')
_CSRF_RE = re.compile(r'"csrf_token":\s*"([^"]+)"')

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class WebError(RuntimeError):
    """The web API refused the call, or could not be reached."""


class WebGraphQL:
    """Instagram's web GraphQL, driven with the saved session cookie."""

    def __init__(
        self,
        cookies=None,
        cfg=None,
        cache_path=None,
        timeout: int = 20,
        bundles: int = 60,
    ):
        self.cookies = list(cookies or [])
        self.cfg = cfg
        self.timeout = int(timeout or 20)
        # How many bundles are read when the doc ids are looked for.
        self.bundle_limit = int(bundles or 60)
        self.cache_path = Path(cache_path) if cache_path else None
        self._tokens: dict[str, str] = {}
        self._doc_ids: dict[str, str] = {}
        self._doc_ids_at = 0.0
        self._page = ""

    # ------------------------------------------------------------- plumbing
    @classmethod
    def from_config(cls, cfg, cookies=None) -> "WebGraphQL":
        """Build a client from the config and the saved cookie source."""
        if cookies is None:
            cookies = []
            source = str(cfg.get("account.cookies_file", "") or "")
            if source:
                try:
                    text = read_cookie_source(source)
                    cookies = parse_cookie_source(text)
                except OSError as exc:
                    log.warning("could not read the cookie source: %s", exc)
        cache = cfg.get("collab.web.doc_id_cache", "state/web_docids.json")
        path = None
        if cache:
            root = getattr(cfg, "root", None)
            path = Path(str(cache)).expanduser()
            if not path.is_absolute() and root is not None:
                path = Path(root) / path
        return cls(
            cookies=cookies,
            cfg=cfg,
            cache_path=path,
            timeout=int(cfg.get("collab.web.timeout", 20) or 20),
            bundles=int(cfg.get("collab.web.bundles", 60) or 60),
        )

    @property
    def ready(self) -> bool:
        """Are there enough cookies to be logged in?"""
        names = {c.get("name") for c in self.cookies}
        return bool(names & {"sessionid"})

    def cookie_header(self) -> str:
        return cookie_header_from_cookies(self.cookies)

    def _request(
        self,
        url: str,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        with_cookies: bool = True,
    ) -> tuple[int, str]:
        """One HTTP call. Returns the status and the body."""
        head = {
            "User-Agent": USER_AGENT,
            "Accept-Language": "en-US,en;q=0.9",
            "Accept": "*/*",
        }
        if with_cookies:
            header = self.cookie_header()
            if header:
                head["Cookie"] = header
        head.update(headers or {})

        request = urllib.request.Request(url, data=data, headers=head)
        request.add_header("Origin", WEB_HOST)
        request.add_header("Referer", WEB_HOST + "/")

        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = response.read()
                text = body.decode("utf-8", "replace")
                return int(response.status or 200), text
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            return int(exc.code), body
        except urllib.error.URLError as exc:
            raise WebError(f"could not reach Instagram: {exc.reason}") from exc

    # --------------------------------------------------------------- tokens
    def page(self, refresh: bool = False) -> str:
        """The signed-in page, which is where the tokens live."""
        if self._page and not refresh:
            return self._page
        status, text = self._request(INBOX_URL)
        if status >= 400:
            raise WebError(f"the inbox page answered HTTP {status}")
        if "/accounts/login" in text:
            raise WebError("Instagram wants a login — the session cookie is not valid")
        self._page = text
        return text

    def tokens(self, refresh: bool = False) -> dict[str, str]:
        """fb_dtsg, lsd and the app ids, read out of the page."""
        if self._tokens and not refresh:
            return self._tokens
        page = self.page(refresh=refresh)
        dtsg = _DTSG_RE.search(page)
        lsd = _LSD_RE.search(page)
        app = _APP_ID_RE.search(page)
        csrf = _CSRF_RE.search(page)
        cookie_csrf = next(
            (c["value"] for c in self.cookies if c.get("name") == "csrftoken"), ""
        )
        if not dtsg:
            raise WebError("no fb_dtsg on the page — the web app changed its shape")
        self._tokens = {
            "fb_dtsg": dtsg.group(1),
            "lsd": lsd.group(1) if lsd else "",
            "app_id": app.group(1) if app else DEFAULT_APP_ID,
            "asbd_id": DEFAULT_ASBD_ID,
            "csrftoken": csrf.group(1) if csrf else cookie_csrf,
        }
        return self._tokens

    # -------------------------------------------------------------- doc ids
    def _load_cache(self) -> None:
        if not self.cache_path or not self.cache_path.exists():
            return
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(data, dict):
            return
        ids = data.get("doc_ids")
        at = float(data.get("at") or 0)
        if isinstance(ids, dict) and (time.time() - at) < DOC_ID_TTL:
            self._doc_ids = {str(k): str(v) for k, v in ids.items()}
            self._doc_ids_at = at

    def _save_cache(self) -> None:
        if not self.cache_path:
            return
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.cache_path.write_text(
                json.dumps({"at": time.time(), "doc_ids": self._doc_ids}, indent=1),
                encoding="utf-8",
            )
        except OSError as exc:
            log.debug("could not write the doc id cache: %s", exc)

    def doc_ids(self, refresh: bool = False) -> dict[str, str]:
        """Every Relay operation the bundles register, with its doc id."""
        if self._doc_ids and not refresh:
            return self._doc_ids
        if not refresh:
            self._load_cache()
            if self._doc_ids:
                return self._doc_ids

        page = self.page(refresh=refresh)
        scripts = _SCRIPT_RE.findall(page)
        found: dict[str, str] = {}
        for src in scripts[: self.bundle_limit]:
            url = src if src.startswith("http") else urllib.parse.urljoin(WEB_HOST, src)
            try:
                status, text = self._request(url, with_cookies=False)
            except WebError:
                continue
            if status >= 400:
                continue
            for match in _OPERATION_RE.finditer(text):
                name = match.group(1)
                tail = text[match.end(): match.end() + 300]
                doc = _DOC_ID_RE.search(tail)
                if doc:
                    found.setdefault(name, doc.group(1))

        if found:
            self._doc_ids = found
            self._doc_ids_at = time.time()
            self._save_cache()
            log.info("read %d operation ids out of the bundles", len(found))
        return self._doc_ids

    def find(self, pattern: str) -> dict[str, str]:
        """The operations whose name matches a pattern."""
        rx = re.compile(pattern, re.IGNORECASE)
        return {
            name: doc
            for name, doc in self.doc_ids().items()
            if rx.search(name)
        }

    # ----------------------------------------------------------------- call
    @staticmethod
    def fill(template: dict[str, Any], values: dict[str, str]) -> dict[str, Any]:
        """Replace the placeholders in a variables template."""
        out: dict[str, Any] = {}
        for key, value in (template or {}).items():
            if isinstance(value, str):
                for name, replacement in (values or {}).items():
                    value = value.replace("{" + name + "}", str(replacement))
            out[key] = value
        return out

    def call(
        self,
        operation: str,
        variables: dict[str, Any] | None = None,
        doc_id: str = "",
    ) -> dict:
        """One GraphQL call. The payload comes back as it was sent."""
        tokens = self.tokens()
        doc = doc_id or self.doc_ids().get(operation, "")
        if not doc:
            raise WebError(f"the operation {operation} was not found in the bundles")

        body = urllib.parse.urlencode(
            {
                "doc_id": doc,
                "variables": json.dumps(variables or {}),
                "fb_dtsg": tokens["fb_dtsg"],
                "lsd": tokens["lsd"],
                "fb_api_req_friendly_name": operation,
                "fb_api_caller_class": "RelayModern",
                "server_timestamps": "true",
            }
        ).encode("utf-8")

        headers = {
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "X-FB-Friendly-Name": operation,
            "X-FB-LSD": tokens["lsd"],
            "X-IG-App-ID": tokens["app_id"],
            "X-ASBD-ID": tokens["asbd_id"],
            "X-IG-WWW-Claim": "0",
            "X-Requested-With": "XMLHttpRequest",
        }
        if tokens.get("csrftoken"):
            headers["X-CSRFToken"] = tokens["csrftoken"]

        status, text = self._request(GRAPHQL_URL, data=body, headers=headers)
        if status >= 400:
            raise WebError(f"the call answered HTTP {status}: {text[:200]}")
        try:
            payload = json.loads(text or "{}")
        except ValueError as exc:
            raise WebError(f"the answer was not JSON: {text[:200]}") from exc
        return payload if isinstance(payload, dict) else {"data": payload}

    @staticmethod
    def errors(payload: dict) -> list[str]:
        """The error messages in a payload, if there are any."""
        out = []
        for error in (payload or {}).get("errors") or []:
            if isinstance(error, dict):
                out.append(str(error.get("message") or error))
            else:
                out.append(str(error))
        return out

    # ----------------------------------------------------------- operations
    def collab_operations(self) -> dict[str, str]:
        """Every operation that has to do with invitations.

        The collaboration ones, the co-author ones, and the message
        request ones — the Review tap lives among them.
        """
        return self.find(r"collab|coauthor|co-author|invite|messagerequest|message_request")

    def accept_message_request(
        self,
        thread_id: str,
        variables: dict[str, Any] | None = None,
        operation: str = "useIGDirectAcceptMessageRequestMutation",
    ) -> tuple[bool, str]:
        """The Review tap — it opens a message request so the invite is live.

        The private API can approve a message request too; this is the web
        route, and it is the one that works when the app and the web
        client disagree about what a request is.
        """
        values = {"thread_id": str(thread_id), "media_id": "", "user_id": ""}
        template = variables or {"thread_id": "{thread_id}"}
        try:
            payload = self.call(operation, self.fill(template, values))
        except WebError as exc:
            return False, str(exc)
        problems = self.errors(payload)
        if problems:
            return False, problems[0]
        return True, f"the message request was accepted through {operation}"

    def accept_collaboration(
        self,
        media_id: str,
        thread_id: str = "",
        operation: str = "",
        variables: dict[str, Any] | None = None,
    ) -> tuple[bool, str]:
        """Press the Accept button on a collaboration invitation.

        The operation name is read out of the bundles, because Instagram
        renames it from time to time. The variables are a template — the
        probe tool records a real request so the template can be pinned
        against what Instagram actually sends.
        """
        candidates: list[str] = []
        if operation:
            candidates.append(operation)
        else:
            found = self.collab_operations()
            candidates = [
                name
                for name in found
                if re.search(r"accept|invite", name, re.IGNORECASE)
            ]
        if not candidates:
            return False, "no collaboration accept operation was found in the bundles"

        values = {"media_id": str(media_id), "thread_id": str(thread_id)}
        template = variables or {"media_id": "{media_id}"}
        problems: list[str] = []
        for name in candidates:
            try:
                payload = self.call(name, self.fill(template, values))
            except WebError as exc:
                problems.append(str(exc))
                continue
            errors = self.errors(payload)
            if not errors:
                return True, f"accepted through {name}"
            problems.append(f"{name}: {errors[0]}")
        return False, "; ".join(problems[:3])

    @classmethod
    def from_client(cls, client, cfg=None, cache_path=None) -> "WebGraphQL":
        """Build a client from a live instagrapi session.

        The mobile session already carries the cookies the web app wants:
        sessionid, csrftoken, ds_user_id, mid, ig_did, datr and rur.
        """
        cookies = cls._cookies_from(client)

        path = cache_path
        if path is None and cfg is not None:
            cache = cfg.get("collab.web.doc_id_cache", "state/web_docids.json")
            if cache:
                path = Path(str(cache)).expanduser()
                root = getattr(cfg, "root", None)
                if not path.is_absolute() and root is not None:
                    path = Path(root) / path
        return cls(
            cookies=cookies,
            cfg=cfg,
            cache_path=path,
            timeout=int(cfg.get("collab.web.timeout", 20) or 20) if cfg else 20,
            bundles=int(cfg.get("collab.web.bundles", 60) or 60) if cfg else 60,
        )

    @staticmethod
    def _cookies_from(client) -> list[dict]:
        """The cookies of a live session, wherever they are kept.

        The mobile session already carries the cookies the web app wants:
        sessionid, csrftoken, ds_user_id, mid, ig_did, datr and rur.
        """
        # 1. The requests cookie jar of the private session.
        try:
            jar = client.private.session.cookies
            found = [{"name": cookie.name, "value": cookie.value} for cookie in jar]
            if found:
                return found
        except Exception as exc:  # noqa: BLE001
            log.debug("could not read the live cookie jar: %s", exc)

        # 2. The client's own cookie mapping.
        try:
            jar = getattr(client.private, "cookies", None) or {}
            if hasattr(jar, "items"):
                found = [
                    {"name": str(name), "value": str(value)}
                    for name, value in jar.items()
                    if value
                ]
                if found:
                    return found
        except Exception as exc:  # noqa: BLE001
            log.debug("could not read the client cookies: %s", exc)

        # 3. The settings the session saves.
        try:
            saved = client.get_settings().get("cookies") or {}
            return [
                {"name": str(name), "value": str(value)}
                for name, value in saved.items()
                if value
            ]
        except Exception as exc:  # noqa: BLE001
            log.debug("could not read the saved cookies: %s", exc)
        return []
