#!/usr/bin/env python3
"""Find out what this account can see about collaboration invitations.

Read-only: it never accepts, approves, replies or sends anything. It
answers three questions and writes the answers to probe/collab.json:

1. Which conversations look like a collaboration invitation, and what does
   the raw message payload look like?
2. Does the official Graph API list any invitations for this account?
3. How many message requests are waiting?

Run it on the account that receives the invitations — with one waiting
there, if possible, because the answer is much more useful then:

    python3 tools/probe_collab.py
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ibot import log as logmod  # noqa: E402
from ibot.config import load as load_config  # noqa: E402
from ibot.invites import looks_like_invite  # noqa: E402
from ibot.session import SessionManager  # noqa: E402
from ibot.webapi import WebGraphQL  # noqa: E402

logmod.setup("INFO")

# Words that mean "this might be an invitation" even when the sentence is
# not one of the known ones. The probe is wider than the bot on purpose:
# its job is to find the sentences the bot does not know yet.
HINTS = ("collab", "invite", "co-author", "coauthor", "collaborator")


def _raw(message) -> dict:
    """The payload behind a message, as far as it can be seen."""
    for attribute in ("raw", "item", "_raw"):
        value = getattr(message, attribute, None)
        if isinstance(value, dict) and value:
            return value
    for method in ("model_dump", "dict"):
        fn = getattr(message, method, None)
        if callable(fn):
            try:
                value = fn()
            except Exception:  # noqa: BLE001
                continue
            if isinstance(value, dict) and value:
                return value
    return {}


def _interesting(text: str) -> bool:
    body = (text or "").lower()
    return any(hint in body for hint in HINTS)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    root = Path(args.root).expanduser().resolve()
    out_dir = Path(args.out).expanduser() if args.out else root / "probe"
    out_dir.mkdir(parents=True, exist_ok=True)

    cfg = load_config(root)
    session = SessionManager(cfg)
    api = session.open()

    report: dict = {"account": "", "requests": [], "graph": {}, "error": ""}

    try:
        report["account"] = session.status().username
    except Exception as exc:  # noqa: BLE001
        report["error"] = str(exc)

    # 1. The inbox and the message requests.
    for label, fetch in (
        ("requests", lambda: api.pending_threads(amount=20)),
        ("inbox", lambda: api.threads(amount=20)),
    ):
        try:
            threads = fetch() or []
        except Exception as exc:  # noqa: BLE001
            report.setdefault("errors", []).append(f"{label}: {exc}")
            continue
        for thread in threads:
            for message in thread.messages:
                text = message.text or ""
                if not text or not _interesting(text):
                    continue
                report["requests"].append(
                    {
                        "where": label,
                        "thread_id": thread.id,
                        "message_id": message.id,
                        "username": message.username,
                        "item_type": message.item_type,
                        "text": text[:400],
                        "known_pattern": looks_like_invite(text, message.item_type),
                        "raw": _raw(message),
                    }
                )

    # 2. The web client. The Accept button on the invite card is a
    #    GraphQL operation, and the bundles carry its name and its id.
    try:
        web = WebGraphQL.from_client(api.cl, cfg)
        report["web"] = {"ready": web.ready}
        if web.ready:
            tokens = web.tokens()
            report["web"]["tokens"] = {
                key: ("set" if value else "empty")
                for key, value in tokens.items()
            }
            report["web"]["operations"] = web.collab_operations()
        else:
            report["web"]["note"] = (
                "no sessionid in the cookie source — the web client cannot sign in"
            )
    except Exception as exc:  # noqa: BLE001
        report["web"] = {"error": str(exc)}

    path = out_dir / "collab.json"
    path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")

    print(f"account      : @{report['account']}")
    print(f"candidates   : {len(report['requests'])}")
    for row in report["requests"]:
        mark = "known" if row["known_pattern"] else "NEW "
        print(f"  [{mark}] {row['where']:8s} @{row['username']:20s} {row['text'][:90]!r}")
    print(f"web client  : {json.dumps(report.get('web', {}), default=str)[:400]}")
    print(f"report       : {path}")

    try:
        api.close()
    except Exception:  # noqa: BLE001
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
