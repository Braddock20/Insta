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
    },
    "network": {
        # The proxy is only needed if the account is used from a country
        # Instagram does not expect. Leave it empty otherwise.
        "proxy": "",
        # A small random delay between API calls, in seconds. It looks human
        # and it keeps the request rate far away from any limit.
        "delay_range": [1, 3],
        "request_timeout": 10,
        "session_retries": 3,
    },
    "state": {
        "database": "state/igbot.db",
    },
    "speed": {
        # How many things are read at the same time.
        "commands_parallel": 8,
        # How many names Instagram gives back per page.
        "page_size": 200,
        # Drop the human pause while a read-only scan is running.
        "turbo": True,
        # A pause between the pages of a scan, in milliseconds.
        "request_delay_ms": 40,
    },
    "jobs": {
        # How many long commands may run at the same time.
        "max_parallel": 3,
        # How often a running job posts its progress, in seconds.
        "progress_interval_seconds": 8,
    },
    "requests": {
        # The request desk. Off by default: accepting a message request
        # is visible to the sender, so it is the account owner's call.
        "auto_accept": False,
        # How often the requests inbox is looked at, in seconds.
        "every_seconds": 20,
        # Only accept requests that read like a collaboration.
        "only_collab": False,
        # Only accept requests from people you already follow.
        "following_only": False,
        # Words that make a request count as a collaboration. Empty means
        # the built-in list is used.
        "collab_keywords": [],
        # Names that are never accepted, separated by commas.
        "block_list": "",
        # How many requests may be accepted in one hour.
        "max_per_hour": 20,
        # How many requests are read per pass.
        "amount": 20,
        # The pause between two acceptances, in seconds.
        "gap_min": 4,
        "gap_max": 12,
        # Say so in the note-to-self conversation when one is accepted.
        "notify": True,
    },
    "unfollow": {
        # The master switch for removing the accounts that do not follow
        # back. Nothing is removed while this is false.
        "enabled": True,
        # Rehearse instead of act.
        "dry_run": False,
        # How many to remove in one run. 0 means no limit.
        "limit": 0,
        # The pause between two removals, in seconds.
        "gap_min": 2,
        "gap_max": 5,
        # A longer pause every so many removals, in seconds.
        "breather_every": 25,
        "breather_min": 25,
        "breather_max": 75,
        # Ask Instagram whether the account still follows back, right
        # before it is removed.
        "verify_first": True,
        # Accounts that are never removed, separated by commas.
        "whitelist": "",
        # Skip the verified accounts / the private accounts.
        "skip_verified": False,
        "skip_private": False,
    },
    "behaviour": {
        "poll_seconds": 45,
        "thread_count": 25,
        "read_requests": True,
        "reply_delay_min": 12,
        "reply_delay_max": 55,
        "cooldown_seconds": 900,
        "hourly_cap": 8,
        "daily_cap": 25,
        "global_daily_cap": 120,
        "baseline_only": False,
        "accept_requests": False,
        "automations_every_seconds": 900,
        # Caps for the *visible* actions — likes, follows, story replies.
        # These are tighter than the DM caps on purpose: a burst of follows
        # and likes is what makes an account look automated.
        "action_caps": {
            "like": {"hourly": 20, "daily": 100},
            "unlike": {"hourly": 20, "daily": 100},
            "follow": {"hourly": 5, "daily": 20},
            "unfollow": {"hourly": 5, "daily": 20},
            "comment_reply": {"hourly": 8, "daily": 30},
            "story_reply": {"hourly": 5, "daily": 20},
            "story_view": {"hourly": 20, "daily": 80},
            "story_like": {"hourly": 20, "daily": 80},
            "story_post": {"hourly": 2, "daily": 6},
        },
    },
    "automations": {
        # Off by default. A reaction rule is a visible action triggered by
        # someone else's action, so it is opt-in like everything else.
        "enabled": False,
        "rules": [],
        "schedules": [],
        # The default state of each automatic action. The /auto commands in
        # the DM change these at runtime.
        "default_view": False,
        "default_like": False,
        "default_story": False,
        "default_follow": False,
        "default_comment": False,
        "default_note": True,
        "default_welcome": False,
        "default_storypost": False,
        # The message a new follower gets. {username} and {name} are filled in.
        "welcome_message": "Thanks for following! If you have any questions, just send us a message.",
        # The answer a new comment gets.
        "comment_message": "Thanks for the comment! {username} — we really appreciate it.",
        # How many of your own posts to check for comments.
        "comment_posts": 3,
        # A folder of photos that are published as stories, one per run.
        "story_folder": "",
        "story_caption": "",
    },
    "risk": {
        # How many API calls the bot may make in an hour. Instagram's own
        # limits are far higher, but a bot that makes a few hundred calls
        # an hour looks exactly like a person using the app.
        "requests_per_hour": 600,
        # The total number of visible actions per day — likes, follows,
        # story views, comments, welcomes — whatever the per-kind caps say.
        "daily_visible_ceiling": 60,
        # The pause between any two visible actions, in seconds. The bot
        # picks a random time inside this range.
        "min_visible_gap_seconds": 20,
        "max_visible_gap_seconds": 75,
        # How many visible actions may happen inside one burst window.
        "burst_limit": 3,
        "burst_window_seconds": 600,
        # The same text is never sent twice inside this window.
        "dedupe_hours": 12,
        # A new account is allowed very little at first: the budget is
        # 15% on day 1, 40% after two days, 70% after six, and the full
        # amount after thirteen.
        "warmup_days": [2, 6, 13],
        # How long the bot stops acting when Instagram pushes back.
        "safe_mode_minutes": 60,
    },
    "protocol": {
        # How often the bot checks whether its app identity still works.
        "reprobe_seconds": 86400,
        # Where the working identity is remembered.
        "protocol_file": "state/protocol.json",
    },
    "realtime": {
        # Use Instagram's push channel. When it works, answers go out in
        # seconds instead of waiting for the next poll.
        "enabled": True,
    },
    "api": {
        "enabled": False,
        "port": 8000,
    },
    "keepalive": {
        # Pings the bot's own health endpoint so a free Render instance is
        # never put to sleep while it is waiting for a customer.
        "enabled": True,
        "host": "127.0.0.1",
        "interval_seconds": 240,
    },
    "reply": {
        "default_reply": "Thanks for reaching out! We've got your message and will reply shortly.",
        # Put a marker in front of every answer so it is obvious which
        # messages are from the bot. Set it to "" to turn it off.
        "marker": "",
        "rules": [],
        "ai": {
            "enabled": False,
            "endpoint": "",
            "api_key_env": "OPENAI_API_KEY",
            "model": "gpt-4o-mini",
            "timeout": 20,
            "max_tokens": 160,
        },
    },
    "publishing": {
        "caption_file": "",
        "media_file": "",
        "media_url": "",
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
        "IGBOT_DEFAULT_REPLY": ("reply", "default_reply"),
        "IGBOT_AI_ENDPOINT": ("reply", "ai", "endpoint"),
        "IGBOT_AI_KEY": ("reply", "ai", "api_key"),
        "IGBOT_AI_MODEL": ("reply", "ai", "model"),
        "IGBOT_AI_ENABLED": ("reply", "ai", "enabled"),
        "IGBOT_BASELINE_ONLY": ("behaviour", "baseline_only"),
        "IGBOT_ACCEPT_REQUESTS": ("behaviour", "accept_requests"),
        "IGBOT_AUTOMATIONS_ENABLED": ("automations", "enabled"),
        "IGBOT_REALTIME_ENABLED": ("realtime", "enabled"),
        "IGBOT_RISK_CEILING": ("risk", "daily_visible_ceiling"),
        "IGBOT_PROTOCOL_FILE": ("protocol", "protocol_file"),
        "IGBOT_API_ENABLED": ("api", "enabled"),
        "IGBOT_API_PORT": ("api", "port"),
        "IGBOT_KEEPALIVE_ENABLED": ("keepalive", "enabled"),
        "IGBOT_LOG_LEVEL": ("logging", "level"),
        "IGBOT_LOG_FILE": ("logging", "file"),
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
