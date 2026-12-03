"""Collaboration invitations: finding them, accepting them, answering them.

An account can invite another to co-author a post. The invitation arrives
as a direct message and — for accounts that do not follow each other — as a
message request that nobody reads until it is approved.

There are two ways to accept one, and the bot uses both:

* the web client (see ibot/webapi.py) — the real Accept button. It runs
  on the same session cookie the bot already has: no Facebook Page, no
  access token, no second login.
* the private API — the invitation is a message request, so approving the
  request opens the conversation. Instagram publishes no private endpoint
  for the Accept button itself, so on this path alone the bot can open the
  thread and answer the inviter.

Every accept is a visible action: it puts a post on your profile. So it
goes through the same guardrails as a follow or a like — the caps, the gap
between two visible actions, the daily ceiling and the warm-up ramp. The
feature is off by default and starts as a rehearsal, because an account
that accepts every invitation the moment it arrives is exactly the profile
the systems look for.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from . import log
from .client.base import CollabInvite
from .store import day_start

log = log.get(__name__)

KIND_ACCEPT = "collab:accept"
KIND_SEEN = "collab:seen"


@dataclass
class AcceptResult:
    """What happened when the bot pressed Accept."""

    ok: bool
    detail: str
    # True when the collaboration itself was accepted, not merely the
    # message request that carried the invitation.
    real: bool = False
    # True when trying again will not help, so the invitation should not
    # be picked up on every pass.
    permanent: bool = False
    # Whether the inviter got the answer, and whether the owner was told.
    replied: bool = False
    notified: bool = False


@dataclass
class CollabSummary:
    """What one pass over the invitations produced."""

    found: int = 0
    accepted: int = 0
    skipped: int = 0
    failed: int = 0
    notified: int = 0
    errors: list[str] = field(default_factory=list)

    def summary(self) -> str:
        return (
            f"invites={self.found} accepted={self.accepted} "
            f"skipped={self.skipped} failed={self.failed}"
        )


class CollabBot:
    """Finds collaboration invitations and accepts them."""

    def __init__(self, client, cfg, store, guardrails=None, risk=None):
        self.client = client
        self.cfg = cfg
        self.store = store
        self.guardrails = guardrails
        self.risk = risk

    # ------------------------------------------------------------- settings
    def _enabled(self) -> bool:
        """Is the automatic acceptance on? The toggle lives in the database."""
        raw = self.store.kv_get("auto:collab") if self.store is not None else None
        if raw is None:
            return bool(self.cfg.get("automations.default_collab", False))
        return str(raw).lower() in ("1", "true", "on", "yes")

    def enabled(self) -> bool:
        """Is the automatic acceptance on?"""
        return self._enabled()

    def dry_run(self) -> bool:
        """A rehearsal: report what would happen, change nothing."""
        return bool(self.cfg.get("collab.dry_run", True))

    def daily_cap(self) -> int:
        return int(self.cfg.get("collab.daily_cap", 5) or 0)

    def _list(self, key: str) -> list[str]:
        """A comma-separated list. The runtime list wins over the config."""
        kv_key = key.replace(".", ":")
        raw = None
        if self.store is not None:
            raw = self.store.kv_get(kv_key)
        if raw is None:
            raw = str(self.cfg.get(key, "") or "")
        return [
            item.strip().lstrip("@").lower()
            for item in str(raw).split(",")
            if item.strip()
        ]

    def allowlist(self) -> list[str]:
        return self._list("collab.allowlist")

    def blocklist(self) -> list[str]:
        return self._list("collab.blocklist")

    def accepted_today(self) -> int:
        if self.store is None:
            return 0
        return int(self.store.count(KIND_ACCEPT, day_start()))

    # --------------------------------------------------------------- invites
    def pending(self, amount: int = 0, force: bool = False) -> list[CollabInvite]:
        """Every invitation that has not been handled yet.

        The scan costs two API calls, and the automatic pass runs often,
        so it is throttled. A person who asks for the list gets a fresh
        one straight away.
        """
        if not force and self.store is not None:
            interval = int(self.cfg.get("collab.scan_interval_seconds", 300) or 0)
            last = float(self.store.kv_get("collab:last_scan", "0") or 0)
            if interval and last and (time.time() - last) < interval:
                return []
        if self.store is not None:
            self.store.kv_set("collab:last_scan", str(time.time()))

        count = amount or int(self.cfg.get("collab.scan_amount", 20) or 20)
        try:
            found = self.client.collaboration_invites(amount=count) or []
        except Exception as exc:  # noqa: BLE001
            log.warning("could not read the collaboration invitations: %s", exc)
            return []
        return [invite for invite in found if not self._already_handled(invite)]

    def _already_handled(self, invite: CollabInvite) -> bool:
        key = getattr(invite, "key", "") or ""
        if not key or self.store is None:
            return False
        return bool(self.store.has_fingerprint(f"{KIND_SEEN}:{key}"))

    def _mark_handled(self, invite: CollabInvite) -> None:
        if self.store is None:
            return
        self.store.record(
            KIND_SEEN,
            fingerprint=f"{KIND_SEEN}:{getattr(invite, 'key', '')}",
            detail=invite.owner_username,
        )

    # --------------------------------------------------------------- filters
    def allowed(self, invite: CollabInvite) -> tuple[bool, str]:
        """May this invitation be accepted right now?"""
        name = (invite.owner_username or "").strip().lower()

        allow = self.allowlist()
        if allow and name not in allow:
            return False, f"@{name} is not on the allowlist"

        block = self.blocklist()
        if name in block:
            return False, f"@{name} is on the blocklist"

        cap = self.daily_cap()
        if cap:
            used = self.accepted_today()
            if used >= cap:
                return False, f"today's collaboration cap is spent ({used}/{cap})"

        target = name or getattr(invite, "key", "") or "invite"

        if self.guardrails is not None:
            decision = self.guardrails.check_action("collab_accept", target=target)
            if not decision.allowed:
                return False, decision.reason

        if self.risk is not None:
            decision = self.risk.check_visible("collab", target=target)
            if not decision.allowed:
                return False, decision.reason

        return True, ""

    # ---------------------------------------------------------------- accept
    def accept(self, invite: CollabInvite, force: bool = False) -> AcceptResult:
        """Accept one invitation.

        force is used by the explicit command: it steps over the rehearsal
        and the lists, because the person asked for it, but the caps still
        apply.
        """
        if force:
            target = (
                invite.owner_username or getattr(invite, "key", "") or "invite"
            ).lower()
            if self.guardrails is not None:
                decision = self.guardrails.check_action("collab_accept", target=target)
                if not decision.allowed and not decision.already_satisfied:
                    return AcceptResult(False, decision.reason)
            if self.risk is not None:
                # The pause between two visible actions is for the actions
                # the bot takes on its own. This one was asked for.
                decision = self.risk.check_visible("collab", target=target, ignore_gap=True)
                if not decision.allowed:
                    return AcceptResult(False, decision.reason)
        else:
            allowed, reason = self.allowed(invite)
            if not allowed:
                return AcceptResult(False, reason)

        try:
            result = self._accept(invite)
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "could not accept the invitation from @%s: %s", invite.owner_username, exc
            )
            return AcceptResult(False, str(exc))

        if not result.ok:
            return result

        self._mark_handled(invite)
        if self.store is not None:
            self.store.record(
                KIND_ACCEPT,
                thread_id=invite.owner_username,
                detail=getattr(invite, "key", ""),
            )
        if self.guardrails is not None:
            self.guardrails.record_action(
                "collab_accept",
                target=invite.owner_username or getattr(invite, "key", ""),
                detail=getattr(invite, "key", ""),
            )
        if self.risk is not None:
            self.risk.record_visible(
                "collab",
                target=invite.owner_username or getattr(invite, "key", ""),
                detail=getattr(invite, "key", ""),
            )
        log.info(
            "accepted a collaboration invite from @%s (%s)",
            invite.owner_username,
            result.detail,
        )

        # The inviter is answered and the owner is told — whether the
        # invitation was accepted by the clock or by hand.
        result.replied = self.reply_to_inviter(invite, result.real)
        result.notified = self.notify_me(invite, accepted=True, detail=result.detail)
        return result

    def _accept(self, invite: CollabInvite) -> AcceptResult:
        """Press the Accept button, wherever it can be pressed.

        The client says what happened: a real accept comes back as
        "accepted through ...", while a message request that was only
        approved says so in as many words.
        """
        try:
            ok, note = self.client.accept_collaboration_invite(invite)
        except Exception as exc:  # noqa: BLE001
            return AcceptResult(False, str(exc))

        if ok:
            return AcceptResult(True, note, real="accepted through" in note)

        if "one tap" in note or "not a message request" in note:
            return AcceptResult(False, note, permanent=True)
        return AcceptResult(False, note)

    # ---------------------------------------------------------- notifications
    def notify_me(self, invite: CollabInvite, accepted: bool, detail: str = "") -> bool:
        """Send the account owner a note about what happened."""
        if not bool(self.cfg.get("collab.notify_me", True)):
            return False
        try:
            me = self.client.whoami()
        except Exception as exc:  # noqa: BLE001
            log.debug("could not find the account for the notification: %s", exc)
            return False

        mark = "✅" if accepted else "⚠️"
        lines = [f"{mark} collaboration invite — @{invite.owner_username}"]
        if invite.caption:
            lines.append(f"📸 {invite.caption[:140]}")
        if detail:
            lines.append(detail)
        text = "\n".join(lines)
        try:
            result = self.client.send_to_user(me.username, text)
        except Exception as exc:  # noqa: BLE001
            log.warning("could not send the collaboration notice: %s", exc)
            return False
        return bool(getattr(result, "ok", False))

    def reply_to_inviter(self, invite: CollabInvite, real: bool) -> bool:
        """Answer the person who invited you."""
        key = "collab.reply_to_inviter" if real else "collab.reply_to_inviter_pending"
        template = str(self.cfg.get(key, "") or "").strip()
        if not template:
            return False
        text = template.replace("{username}", invite.owner_username).replace(
            "{name}", invite.owner_username
        )
        if self.risk is not None:
            decision = self.risk.check_reply()
            if not decision.allowed:
                log.info("no answer to @%s: %s", invite.owner_username, decision.reason)
                return False
        try:
            if getattr(invite, "thread_id", ""):
                result = self.client.send_text(invite.thread_id, text)
            else:
                result = self.client.send_to_user(invite.owner_username, text)
        except Exception as exc:  # noqa: BLE001
            log.warning("could not answer @%s: %s", invite.owner_username, exc)
            return False
        if getattr(result, "ok", False) and self.risk is not None:
            self.risk.record_reply(text=text, target=invite.owner_username)
        return bool(getattr(result, "ok", False))

    # ------------------------------------------------------------------- run
    def run_once(self, limit: int = 0) -> CollabSummary:
        """Look at the invitations and accept the ones that may be accepted."""
        summary = CollabSummary()
        if not self._enabled():
            return summary

        invites = self.pending()
        summary.found = len(invites)
        if not invites:
            return summary

        for invite in invites[: limit or None]:
            allowed, reason = self.allowed(invite)
            if not allowed:
                summary.skipped += 1
                log.info(
                    "no collaboration invite from @%s: %s", invite.owner_username, reason
                )
                continue

            if self.dry_run():
                log.info(
                    "rehearsal: the invitation from @%s would be accepted",
                    invite.owner_username,
                )
                summary.skipped += 1
                # The owner is told once per invitation, not once per pass.
                first_time = True
                if self.store is not None:
                    first_time = self.store.record(
                        "collab:rehearsal",
                        fingerprint=f"collab:rehearsal:{getattr(invite, 'key', '')}",
                        detail=invite.owner_username,
                    )
                if first_time and self.notify_me(
                    invite, accepted=False, detail="rehearsal — nothing was changed"
                ):
                    summary.notified += 1
                continue

            result = self.accept(invite, force=True)
            if not result.ok:
                summary.failed += 1
                summary.errors.append(f"@{invite.owner_username}: {result.detail}")
                if result.permanent:
                    self._mark_handled(invite)
                if self.notify_me(invite, accepted=False, detail=result.detail):
                    summary.notified += 1
                continue

            summary.accepted += 1
            summary.notified += int(result.replied) + int(result.notified)

        return summary
