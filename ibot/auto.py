"""The automatic follow from the suggestion list.

Instagram hands over a list of accounts it thinks you should follow —
the "Suggested for you" carousel in the phone app. This module follows
that list on its own clock, so the bot can keep the account growing
without anybody sending a command.

It is off by default. ``/autofollow on`` turns it on, ``/autofollow
off`` turns it off, and the switch is remembered across restarts.

Two rules keep it honest:

* it never follows the same account twice — the names it has already
  seen are remembered;
* it follows at most ``suggestions.follow_per_run`` accounts per run,
  with the same gaps and the same caps as a manual command.
"""

from __future__ import annotations

import time

from . import log

log = log.get(__name__)


class AutoFollower:
    """Follows the suggestion list by itself."""

    def __init__(self, client, cfg, store, router=None, risk=None):
        self.client = client
        self.cfg = cfg
        self.store = store
        # The router owns the follow logic — the same code path a manual
        # command uses, so the caps and the gaps behave identically.
        self.router = router
        self.risk = risk
        self.notify = None

    # ---------------------------------------------------------------- switch
    def enabled(self) -> bool:
        if self.store is None:
            return False
        raw = self.store.kv_get("auto:follow_suggestions")
        if raw is None:
            return False
        return str(raw).lower() in ("1", "true", "on", "yes")

    def set_enabled(self, value: bool) -> None:
        if self.store is not None:
            self.store.kv_set("auto:follow_suggestions", "on" if value else "off")

    # ----------------------------------------------------------------- clock
    def last_run(self) -> float:
        if self.store is None:
            return 0.0
        try:
            return float(self.store.kv_get("suggestions:last_run_ts", 0) or 0)
        except (TypeError, ValueError):
            return 0.0

    def every(self) -> int:
        try:
            return int(self.cfg.get("suggestions.every_seconds", 900) or 900)
        except (TypeError, ValueError):
            return 900

    def due(self) -> bool:
        """Is it time for a run?"""
        if not self.enabled():
            return False
        if not bool(self.cfg.get("suggestions.enabled", True)):
            return False
        if self.risk is not None and self.risk.in_safe_mode():
            return False
        return (time.time() - self.last_run()) >= self.every()

    # ------------------------------------------------------------------- run
    def run_once(self, notify: bool = True) -> str:
        """Follow a few of the suggestions. Returns the answer."""
        if self.router is None:
            return "the command router is not attached"
        try:
            answer = self.router.follow_suggestions_now()
        except Exception as exc:  # noqa: BLE001
            log.warning("the automatic follow failed: %s", exc)
            return f"the automatic follow failed: {exc}"
        if self.store is not None:
            self.store.kv_set("suggestions:last_run_ts", str(time.time()))
        if notify and self.notify is not None:
            try:
                self.notify(str(answer))
            except Exception as exc:  # noqa: BLE001
                log.warning("could not post the automatic answer: %s", exc)
        return str(answer)
