#!/usr/bin/env python3
"""Probe the private API for the follow-suggestions endpoint.

Instagram does not document any of this, and the shape of the answer
changes. So the endpoint is *pinned from a real request* instead of
guessed: this script asks a list of candidate paths, prints what each one
answered, and says which of them actually returned accounts.

Read-only. It never follows, never unfollows and never writes anything.

    python tools/probe_suggestions.py --cookie secrets/cookies.txt
    python tools/probe_suggestions.py --sessionid "$IGBOT_SESSIONID"
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import requests  # noqa: E402

from ibot.cookies import parse_cookie_source, read_cookie_source  # noqa: E402

API = "https://i.instagram.com/api/v1"
APP_ID = "567067343352427"
UA = (
    "Instagram 449.0.0.52.84 Android (34/14; 480dpi; 1344x2992; "
    "Google/google; Pixel 8 Pro; husky; husky; en_US; 1079242191)"
)

# Every candidate the app is known to use for "who should I follow".
CANDIDATES = [
    "discover/chaining/?target_id={uid}",
    "discover/chaining/?target_id={uid}&media_type=photo",
    "friendships/suggested_users/?target_id={uid}",
    "friendships/show_suggested_users/?target_id={uid}",
    "friendships/suggestions/?target_id={uid}",
    "friendships/friendship_suggestions/?target_id={uid}",
    "users/{uid}/suggested_users/",
    "discover/suggested_users/?target_id={uid}",
    "friendships/following_suggestions/?target_id={uid}",
    "friendships/pendings/",
    "users/{uid}/info/",
]


def headers(cookies: dict[str, str]) -> dict[str, str]:
    out = {
        "User-Agent": UA,
        "X-IG-App-ID": APP_ID,
        "Accept": "*/*",
        "Referer": "https://www.instagram.com/",
    }
    token = cookies.get("csrftoken", "")
    if token:
        out["X-CSRFToken"] = token
    jar = "; ".join(f"{k}={v}" for k, v in cookies.items() if k in ("sessionid", "csrftoken", "mid", "ig_did"))
    if jar:
        out["Cookie"] = jar
    return out


def summarise(payload) -> str:
    if not isinstance(payload, dict):
        return f"not an object: {type(payload).__name__}"
    keys = sorted(payload.keys())
    users = payload.get("users")
    if isinstance(users, list):
        names = []
        for u in users[:5]:
            if isinstance(u, dict):
                names.append(str(u.get("username") or u.get("pk") or "?"))
        return f"users={len(users)} sample={names}"
    if isinstance(payload.get("sections"), list):
        return f"sections={len(payload['sections'])}"
    return f"keys={keys[:12]}"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cookie", default="secrets/cookies.txt", help="cookie file or literal header")
    ap.add_argument("--sessionid", default="", help="just the sessionid value")
    ap.add_argument("--uid", default="", help="your own numeric user id")
    ap.add_argument("--timeout", type=int, default=20)
    args = ap.parse_args()

    cookies: dict[str, str] = {}
    if args.sessionid:
        cookies["sessionid"] = args.sessionid
        cookies.setdefault("csrftoken", "")
    else:
        text = read_cookie_source(args.cookie)
        for c in parse_cookie_source(text):
            cookies[c["name"]] = c["value"]

    if not cookies.get("sessionid"):
        print("no sessionid found — pass --sessionid or --cookie", file=sys.stderr)
        return 2

    head = headers(cookies)
    session = requests.Session()

    uid = args.uid
    if not uid:
        r = session.get(
            f"{API}/users/self/?username=door2gem",
            headers=head,
            timeout=args.timeout,
        )
        try:
            uid = str((r.json().get("user") or {}).get("pk") or "")
        except Exception:
            uid = ""
    if not uid:
        # ds_user_id is the account's own id and it is in the cookie jar.
        uid = str(cookies.get("ds_user_id", ""))
    print(f"user id: {uid or '(unknown)'}")

    for path in CANDIDATES:
        url = f"{API}/{path.format(uid=uid)}"
        try:
            r = session.get(url, headers=head, timeout=args.timeout)
        except Exception as exc:  # noqa: BLE001
            print(f"\n{path}\n  ERROR {exc}")
            continue
        body = r.text or ""
        try:
            payload = r.json()
        except Exception:
            payload = None
        print(f"\n{path}\n  HTTP {r.status_code} · {summarise(payload) if payload is not None else body[:120]}")
        if r.status_code == 200 and isinstance(payload, dict) and payload.get("users"):
            out = Path("state/scan/suggestions_raw.json")
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(payload, indent=1)[:200000], encoding="utf-8")
            print(f"  saved the first good answer to {out}")
            break
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
