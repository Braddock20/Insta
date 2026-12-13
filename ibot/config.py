"""Configuration loading.

Precedence, lowest to highest:

    built-in defaults
    config.yaml            (shipped example, user-edited)
    config.local.yaml      (gitignored, machine-specific overrides)
    environment variables  (IGBOT_*)
    explicit CLI flags

Everything the user is likely to want to change lives in ``config.yaml``.
"""

from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any

import yaml

DEFAULTS: dict[str, Any] = {
    "account": {
        "username": "",
        "cookies_file": "secrets/cookies.txt",
        "password": "",
    },
    "session": {
        # Where the device identity and the live session are stored. This
        # file is what makes the bot look like the same phone on every
        # start — without it Instagram sees a new device each time.
        "settings_file": "state/session.json",
        # When Instagram revokes the session, the bot waits this long before
        # it tries to log in again. Every attempt is a login call, and
        # Instagram counts those against the account.
        "dead_retry_gap_seconds": 900,
    },
    "network": {
        # The proxy is only needed if the account is used from a country
        # Instagram does not expect. Leave it empty otherwise.
        "proxy": "",
        # The pause before every request, in seconds. instagrapi calls
        # this "request_timeout", which is a confusing name: it is a
        # sleep, not a timeout. Ten seconds of it turns a scan of two
        # hundred pages into an hour of sleeping.
        "request_pause": 0.5,
        # The random part of the pause, in seconds.
        "delay_range": [0.05, 0.35],
        # How long a request may take before it is given up on.
        "request_timeout": 20,
        "session_retries": 3,
    },
    # How fast the bot works.
    "speed": {
        # Which engine reads the connection lists.
        #   auto   — the Rust engine when it is built, Python otherwise
        #   rust   — always the Rust engine (it fails if it is not built)
        #   python — always Python
        "engine": "auto",
        # How many things happen at the same time.
        "commands_parallel": 16,
        # How many names Instagram gives back per page. 200 is the most the
        # private API hands over in one go.
        "page_size": 200,
        # Drop the human pause while a read-only scan is running.
        "turbo": True,
        # A pause between the pages of a scan, in milliseconds. The engine
        # jitters it, so the pages never come at exactly the same rhythm.
        "request_delay_ms": 120,
        # How long a scan stays good for. A cleanup that walks the lists
        # again straight after a scan doubles the traffic for nothing —
        # and the traffic is what gets an account noticed.
        "scan_reuse_minutes": 15,
        # A longer pause every so many pages of a scan. Instagram hands
        # this endpoint back twenty-five names at a time, so a big
        # account is hundreds of pages.
        "page_breather_every": 20,
        "page_breather_ms": 3000,
    },
    # Where the follower and following lists are kept.
    "scan": {
        "out_dir": "state/scan",
    },
    # Long commands run in the background so the bot keeps answering.
    "jobs": {
        "max_parallel": 3,
        "progress_interval_seconds": 8,
    },
    # Following people.
    "follow": {
        "enabled": True,
        # The pause between two follows, in seconds.
        "gap_min": 2,
        "gap_max": 5,
        # How many follows happen at the same time.
        #
        # One. The app never sends two follows in the same instant, and
        # the daily cap is the real limit anyway — four at a time does
        # not make the bot faster, it only makes the traffic burstier.
        # Raise it if you know what your account can take.
        "concurrency": 1,
        # How many in one run. 0 means no limit.
        "limit": 0,
    },
    # Removing people.
    "unfollow": {
        # Master switch. Nothing is removed while this is false.
        "enabled": True,
        # The switch for the big one — removing everybody.
        "all_enabled": True,
        # Rehearsal. Off means the command acts immediately.
        "dry_run": False,
        # How many to remove in one run. 0 means no limit.
        "limit": 0,
        # How many in the "unfollow everybody" run. 0 means no limit.
        "all_limit": 0,
        # How old the picture of the graph may be when people are removed.
        #
        # A picture that is not the whole truth is not a picture, and an
        # old one is not a fresh one either. When the last scan was thin
        # or too long ago, the bot refuses to remove anybody and says so.
        "max_graph_age_minutes": 60,
        # The pause between two removals, in seconds.
        "gap_min": 2,
        "gap_max": 5,
        # How many removals happen at the same time. One, for the same
        # reason as the follows: the caps pace the removals, and a burst
        # of four is a burst.
        "concurrency": 1,
        # Accounts that are never removed, separated by commas.
        "whitelist": "",
        # Skip the verified accounts / the private accounts.
        "skip_verified": False,
        "skip_private": False,
        # Ask Instagram, right before each removal, whether that account
        # still follows back. The scan that runs first already knows, so
        # this is off by default — it costs one request per account.
        "verify_first": False,
        # A longer pause every so many removals.
        "breather_every": 25,
        "breather_min": 25,
        "breather_max": 75,
    },
    # The accounts Instagram suggests.
    "suggestions": {
        "enabled": True,
        # How often the automatic run happens, in seconds.
        "every_seconds": 900,
        # How many are followed in one automatic run.
        "follow_per_run": 10,
        # The accounts the suggestion list is built from when Instagram
        # refuses to chain for your own account. Comma separated names.
        "anchors": "",
        # How many anchors are used.
        "anchor_count": 2,
        # How long a fetched suggestion list is reused, in seconds.
        "cache_seconds": 600,
    },
    # Following another account's followers.
    "steal": {
        "enabled": True,
        # How many of their followers are read.
        "limit": 50,
        # The smallest account that still counts as "active". 0 = any.
        "min_followers": 0,
        # Private accounts are skipped by default — a follow request is
        # never confirmed and they never follow back.
        "skip_private": True,
        "skip_verified": False,
    },
    "state": {
        "database": "state/igbot.db",
    },
    "behaviour": {
        # How often the conversation is read, in seconds.
        "poll_seconds": 5,
        # How many conversations are read when the note-to-self thread is
        # not known yet.
        "thread_count": 20,
        # How long to wait before answering. Commands are answered at once.
        "reply_delay_min": 0,
        "reply_delay_max": 2,
        # Reply caps. The bot only answers itself, so these are off.
        "hourly_cap": 0,
        "daily_cap": 0,
        "global_daily_cap": 0,
        # True = read the commands, never run them.
        "baseline_only": False,
        # The caps for the visible actions.
        "action_caps": {
            "follow": {"hourly": 60, "daily": 300},
            # 0 = unlimited — a cleanup is not interrupted by a counter.
            "unfollow": {"hourly": 0, "daily": 0},
        },
    },
    # The risk controls. These are the rules that keep the account from
    # looking automated.
    "risk": {
        # How many API calls per hour.
        "requests_per_hour": 600,
        # The total number of visible actions per day.
        "daily_visible_ceiling": 2000,
        # The pause between any two visible actions, in seconds.
        "min_visible_gap_seconds": 1,
        "max_visible_gap_seconds": 4,
        # How many visible actions may happen inside one burst window.
        "burst_limit": 30,
        "burst_window_seconds": 120,
        # The same text is never sent twice inside this window.
        "dedupe_hours": 12,
        # A new account is allowed very little at first.
        "warmup_days": [2, 6, 13],
        # How long the bot stops acting when Instagram pushes back.
        "safe_mode_minutes": 60,
    },
    # Which app identity the bot wears.
    "protocol": {
        "reprobe_seconds": 86400,
        "protocol_file": "state/protocol.json",
    },
    # Instagram's push channel: answers come in seconds instead of waiting
    # for the next poll. The bot falls back to polling if it cannot connect.
    "realtime": {
        "enabled": True,
    },
    "reply": {
        # A marker in front of every answer, so you can tell them apart in
        # the conversation.
        "marker": "",
    },
    # The HTTP control API.
    "api": {
        "enabled": False,
        "port": 8000,
    },
    "keepalive": {
        # Pings the bot's own health endpoint so a free Render instance is
        # never put to sleep while it is waiting for a command.
        "enabled": True,
        "host": "127.0.0.1",
        "interval_seconds": 240,
    },
    "logging": {
        "level": "INFO",
        "file": "logs/igbot.log",
    },
}


def _deep_merge(base: dict, over: dict) -> dict:
    """Recursively merge ``over`` into a copy of ``base``."""
    out = copy.deepcopy(base)
    for key, value in (over or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _apply_env(cfg: dict) -> dict:
    """Overlay ``IGBOT_*`` environment variables."""
    env = os.environ

    mapping = {
        "IGBOT_COOKIES_FILE": ("account", "cookies_file"),
        "IGBOT_USERNAME": ("account", "username"),
        "IGBOT_PASSWORD": ("account", "password"),
        "IGBOT_PROXY": ("network", "proxy"),
        "IGBOT_POLL_SECONDS": ("behaviour", "poll_seconds"),
        "IGBOT_BASELINE_ONLY": ("behaviour", "baseline_only"),
        "IGBOT_REALTIME_ENABLED": ("realtime", "enabled"),
        "IGBOT_RISK_CEILING": ("risk", "daily_visible_ceiling"),
        "IGBOT_PROTOCOL_FILE": ("protocol", "protocol_file"),
        "IGBOT_API_ENABLED": ("api", "enabled"),
        "IGBOT_API_PORT": ("api", "port"),
        "IGBOT_KEEPALIVE_ENABLED": ("keepalive", "enabled"),
        "IGBOT_LOG_LEVEL": ("logging", "level"),
        "IGBOT_LOG_FILE": ("logging", "file"),
        "IGBOT_UNFOLLOW_ENABLED": ("unfollow", "enabled"),
        "IGBOT_FOLLOW_ENABLED": ("follow", "enabled"),
    }
    for var, path in mapping.items():
        if var not in env:
            continue
        raw = env[var]
        node = cfg
        for part in path[:-1]:
            node = node.setdefault(part, {})
        node[path[-1]] = _coerce(raw, node.get(path[-1]))
    return cfg


def _coerce(raw: str, current: Any) -> Any:
    """Coerce a string env value to the type of the current value."""
    if isinstance(current, bool):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(current, int) and not isinstance(current, bool):
        try:
            return int(raw)
        except ValueError:
            return current
    if isinstance(current, float):
        try:
            return float(raw)
        except ValueError:
            return current
    return raw


class Config:
    """Dotted-access wrapper around the merged config dict."""

    def __init__(self, data: dict[str, Any], root: Path):
        self._data = data
        self.root = root

    def __getitem__(self, key: str) -> Any:
        return self._data[key]

    def get(self, path: str, default: Any = None) -> Any:
        """Fetch a nested value with a dotted path: ``cfg.get('reply.ai.enabled')``."""
        node: Any = self._data
        for part in path.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def set(self, path: str, value: Any) -> None:
        """Set a nested value with a dotted path."""
        parts = path.split(".")
        node = self._data
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = value

    def resolve(self, path: str) -> Path:
        """Resolve a *configured* path value relative to the project root."""
        p = Path(str(self.get(path, "") or "")).expanduser()
        if not str(p) or str(p) == ".":
            return self.root
        return p if p.is_absolute() else (self.root / p)

    def path(self, *parts: str) -> Path:
        """Build a path under the project root.

        Use this for paths the bot itself owns (the state database, the log
        file) rather than values that come from the config file.
        """
        return self.root.joinpath(*[str(p) for p in parts])

    @property
    def data(self) -> dict[str, Any]:
        return self._data

    def dump(self) -> str:
        """Redacted YAML dump — secrets are masked."""
        import re

        text = yaml.safe_dump(self._data, sort_keys=False, allow_unicode=True)
        return re.sub(r"(?im)^(\s*[^#\n]*(?:key|token|secret|password)[^:\n]*:\s*).+$", r"\1<redacted>", text)


def load(root: str | Path = ".", overrides: dict[str, Any] | None = None) -> Config:
    """Load config from ``root``, merging files and environment."""
    root_path = Path(root).expanduser().resolve()
    data = copy.deepcopy(DEFAULTS)

    for name in ("config.yaml", "config.local.yaml"):
        candidate = root_path / name
        if candidate.exists():
            loaded = yaml.safe_load(candidate.read_text(encoding="utf-8")) or {}
            if not isinstance(loaded, dict):
                raise ValueError(f"{candidate} must contain a YAML mapping")
            data = _deep_merge(data, loaded)

    data = _apply_env(data)

    if overrides:
        for key, value in overrides.items():
            if value is None:
                continue
            if "." in key:
                cfg = Config(data, root_path)
                cfg.set(key, value)
            else:
                data[key] = value

    return Config(data, root_path)
