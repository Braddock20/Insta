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
            "collab_accept": {"hourly": 3, "daily": 5},
            "status_post": {"hourly": 2, "daily": 6},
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
        # Accepting a collaboration invitation puts a post on the profile,
        # so it is an automatic action like the rest — off until asked.
        "default_collab": False,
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
    # Collaboration invitations. The automatic acceptance is off by
    # default and starts as a rehearsal — see collab.dry_run.
    "collab": {
        # A rehearsal: the bot reports what it would do and changes
        # nothing. Switch it off when the reports look right.
        "dry_run": True,
        # How many invitations may be accepted in one day.
        "daily_cap": 5,
        # Comma-separated usernames. An empty allowlist means everybody;
        # a name on the blocklist is never accepted.
        "allowlist": "",
        "blocklist": "",
        # How many conversations are read when looking for invitations.
        "scan_amount": 20,
        # The scan costs two API calls, so it is not done on every pass.
        "scan_interval_seconds": 300,
        # Extra sentences that count as an invitation, on top of the ones
        # in ibot/invites.py.
        "invite_patterns": [],
        # What is sent to the person who invited you, once the
        # collaboration itself was accepted.
        "reply_to_inviter": "Thanks for the collaboration invite — accepted! 🙌",
        # What is sent when only the message request was approved.
        "reply_to_inviter_pending": "Thanks for the collaboration invite — accepted. Looking forward to it!",
        # Whether the account owner is told about every invitation.
        "notify_me": True,
        # The unofficial web client. It is the only route that presses
        # the Accept button on the invite card, and it needs nothing
        # beyond the cookie the bot already has.
        "web": {
            "enabled": True,
            # The operation that accepts the invitation. Empty means
            # "find it in the bundles" — Instagram renames it now and
            # then, and the bundles always carry the current name.
            "accept_operation": "",
            # The variables that operation takes. The probe tool
            # (tools/probe_collab.py) records a real request, so this
            # can be pinned against what Instagram actually sends.
            "accept_variables": {"media_id": "{media_id}"},
            # Where the discovered operation ids are kept.
            "doc_id_cache": "state/web_docids.json",
            # How many bundles are read when the ids are looked for.
            "bundles": 60,
            "timeout": 20,
        },
    },
    # Status posts: a line of text drawn onto a card and published.
    "status": {
        # story, feed or both.
        "target": "story",
        # The caption that goes with the card.
        "caption": "",
        # A background image for the card. Empty means the gradient.
        "template": "",
        # A font file. Empty means the one Pillow ships.
        "font": "",
        "bg": "#111827",
        "bg2": "#1f2937",
        "fg": "#ffffff",
        "accent": "#f59e0b",
        # Printed along the bottom of the card.
        "footer": "",
        "width": 1080,
        "height": 1920,
        "max_font_size": 92,
        "min_font_size": 28,
        "folder": "state/status",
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
        "IGBOT_COLLAB_DRY_RUN": ("collab", "dry_run"),
        "IGBOT_COLLAB_CAP": ("collab", "daily_cap"),
        "IGBOT_STATUS_TARGET": ("status", "target"),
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
