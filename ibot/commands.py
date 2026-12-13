"""The command router — following and unfollowing, nothing else.

Every command is sent to yourself in a DM. That is deliberate: Instagram has
no chat-command mechanism, and a DM to yourself is the one channel that is
guaranteed to exist on every account, needs no extra app, and works from the
phone.

The whole surface of the bot is the follow graph:

    /follow @someone              follow one account
    /unfollow @someone            unfollow one account
    /followback                   follow the people who followed you
    /suggestions                  the accounts Instagram suggests
    /autofollow on                follow the suggestions by itself
    /steal @someone               follow that account's followers
    /nonfollowers                 the people you follow that do not follow back
    /unfollowers                  remove every one of them
    /unfollowall confirm          remove everybody you follow
    /scan                         read the whole graph

There is nothing else. The bot cannot post, cannot like, cannot read
somebody's inbox and cannot accept a message request, because the code that
did those things is gone.
"""

from __future__ import annotations

import json
import random
import shlex
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from . import log
from .client.base import Thread
from .risk import human_gap

log = log.get(__name__)


class CommandResult:
    """A command answer that may also carry file attachments (e.g. JSON lists)."""

    def __init__(self, text: str, files: list[str] | None = None):
        self.text = text or ""
        self.files = list(files or [])

    def __str__(self) -> str:
        return self.text

    def __contains__(self, item: object) -> bool:
        """``"something" in answer`` works on the text of the answer."""
        return str(item) in self.text


class CommandError(RuntimeError):
    """A command could not be completed — the message is shown to the user."""


class CommandRouter:
    """Parses and runs commands sent to the bot."""

    def __init__(
        self,
        client,
        cfg,
        store=None,
        guardrails=None,
        session=None,
        risk=None,
        jobs=None,
    ):
        self.client = client
        self.cfg = cfg
        self.store = store
        self.guardrails = guardrails
        self.session = session
        self.risk = risk
        # The background job runner. When it is there, the long
        # commands run beside the inbox instead of inside it.
        self.jobs = jobs
        self.started_at = time.time()
        self._commands: dict[str, tuple[str, Callable[[list[str], Thread], str]]] = {}
        # Long commands: (help, fn(args, thread, progress)).
        self._long: dict[str, tuple[str, Callable[[list[str], Thread, Any], str]]] = {}
        self._register_all()

    # ------------------------------------------------------------- plumbing
    def register(self, name: str, help_text: str):
        """Decorator that adds a command to the table."""

        def wrap(fn: Callable[[list[str], Thread], str]):
            self._commands[name] = (help_text, fn)
            return fn

        return wrap

    def register_long(self, name: str, help_text: str):
        """Decorator that adds a *long* command to the table.

        A long command is one that takes more than a couple of seconds:
        a full scan, a cleanup, a walk of somebody's follower list. When
        a job runner is attached these run in the background, so the inbox
        keeps working and the answer comes back as progress.
        """

        def wrap(fn: Callable[[list[str], Thread, Any], str]):
            self._long[name] = (help_text, fn)
            return fn

        return wrap

    def names(self) -> list[str]:
        return sorted(set(self._commands) | set(self._long))

    def _help_of(self, name: str) -> str:
        entry = self._commands.get(name) or self._long.get(name)
        return entry[0] if entry else ""

    def run(self, text: str, thread: Thread | None = None) -> str:
        """Run a command and return the answer."""
        raw = (text or "").strip()
        if not raw.startswith("/"):
            return ""
        try:
            parts = shlex.split(raw[1:])
        except ValueError:
            parts = raw[1:].split()
        if not parts:
            return "Send a command, or /help to see the list."
        name = parts[0].lower().lstrip("/")
        args = parts[1:]
        if name in self._long:
            return self._run_long(name, args, thread)
        entry = self._commands.get(name)
        if entry is None:
            close = [n for n in self._commands if n.startswith(name[:3])]
            hint = f" Did you mean: {', '.join(close[:3])}?" if close else ""
            return f"Unknown command /{name}.{hint} Try /help."
        _help, fn = entry
        try:
            return fn(args, thread)
        except CommandError as exc:
            return f"⚠️ {exc}"
        except Exception as exc:  # noqa: BLE001
            log.exception("command /%s failed", name)
            return f"❌ /{name} failed: {type(exc).__name__}: {exc}"

    # -------------------------------------------------------- long commands
    def _run_long(self, name: str, args: list[str], thread: Thread | None) -> str:
        """Start a long command, in the background when that is possible."""
        entry = self._long.get(name)
        if entry is None:
            return ""
        _help, fn = entry
        thread_id = str(getattr(thread, "id", "") or "")

        if self.jobs is None:
            # No runner: do the work here, the way it always was.
            try:
                return fn(args, thread, None)
            except CommandError as exc:
                return f"⚠️ {exc}"
            except Exception as exc:  # noqa: BLE001
                log.exception("command /%s failed", name)
                return f"❌ /{name} failed: {type(exc).__name__}: {exc}"

        job = self.jobs.submit(
            kind=name,
            fn=self._long_worker,
            label=f"/{name} " + " ".join(args),
            thread_id=thread_id,
            extra=(fn, args, thread),
        )
        log.info("started job #%s for /%s", job.id, name)
        return (
            f"🚀 job #{job.id} started: /{name}\n"
            "it runs in the background — the bot keeps answering meanwhile, "
            "and the result comes here when it is done. /jobs shows it."
        )

    def _long_worker(self, job, fn, args, thread):
        """The body of a background job."""
        from .jobs import JobProgress

        progress = JobProgress(job, self.jobs)
        return fn(args, thread, progress)

    # ------------------------------------------------------------ utilities
    @property
    def scanner(self):
        """The scanner — the thing that reads the whole follower list."""
        scanner = getattr(self, "_scanner", None)
        if scanner is None:
            from .bulk import Scanner

            scanner = Scanner(self.client, self.store, self.cfg)
            self._scanner = scanner
        return scanner

    def _num(self, path: str, default: int) -> int:
        try:
            return int(self.cfg.get(path, default) or default)
        except (TypeError, ValueError):
            return default

    def _flag(self, path: str, default: bool = False) -> bool:
        return bool(self.cfg.get(path, default))

    def _str(self, path: str, default: str = "") -> str:
        return str(self.cfg.get(path, default) or default)

    def _parallel(self, items: list, fn: Callable[[Any], Any], workers: int | None = None) -> list:
        """Run ``fn`` over ``items`` at the same time. The order is kept."""
        if workers is None:
            workers = self._num("speed.commands_parallel", 16) or 16
        workers = max(1, int(workers))
        if workers == 1 or len(items) <= 1:
            return [fn(item) for item in items]

        def guarded(item):
            try:
                return fn(item)
            except Exception as exc:  # noqa: BLE001
                log.debug("parallel task failed: %s", exc)
                return None

        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(guarded, items))

    def _with_json(self, text: str, data: Any, stem: str = "list") -> CommandResult:
        """Attach a JSON file with the full list so the chat answer stays short."""
        try:
            path = Path(tempfile.gettempdir()) / f"igbot_{stem}_{int(time.time())}.json"
            path.write_text(json.dumps(data, indent=2, default=str, ensure_ascii=False), encoding="utf-8")
            return CommandResult(text, files=[str(path)])
        except Exception as exc:  # noqa: BLE001
            log.debug("could not attach json: %s", exc)
            return CommandResult(text)

    def _limit(self, args: list[str], default: int = 0) -> int:
        """How many of something. 0 means *all of them*."""
        for arg in args:
            text = str(arg).lower()
            if text in ("all", "every", "*"):
                return 0
            if text.isdigit():
                return int(text)
        return default

    @staticmethod
    def _is_count(text: str) -> bool:
        """Is this argument a number of accounts rather than a name?"""
        text = (text or "").strip().lower()
        return text in ("all", "every", "*") or text.isdigit()

    def _user_and_limit(self, args: list[str]) -> tuple[str, int]:
        """Split the arguments of a list command into (user, limit)."""
        args = list(args or [])
        user = ""
        if args and not self._is_count(args[0]):
            user = args[0].lstrip("@")
            args = args[1:]
        return user, self._limit(args)

    def _dump(self, kind: str, user: str, people: list) -> str:
        """Keep the whole list on disk — a DM cannot hold 50,000 names."""
        try:
            from .bulk import write_jsonl

            folder = self.scanner.folder()
            path = folder / f"{kind}-{user}.jsonl"
            write_jsonl(
                path,
                [
                    {
                        "pk": p.user_id,
                        "username": p.username,
                        "full_name": p.full_name,
                        "is_private": p.is_private,
                        "is_verified": p.is_verified,
                    }
                    for p in people
                ],
            )
            return str(path)
        except Exception:  # noqa: BLE001
            return "the state folder"

    def _graph(self, flag: str) -> list[dict]:
        """The connections graph from the database.

        A scan runs first when the graph is empty, so the very first question
        already has an answer.
        """
        if self.store is None:
            raise CommandError("no store attached")
        rows = self.store.connections(flag)
        if rows:
            return rows
        try:
            self.scanner.scan()
        except Exception as exc:  # noqa: BLE001
            raise CommandError(f"the scan failed: {exc}") from exc
        return self.store.connections(flag)

    def _allowed(self, kind: str, target: str = "") -> bool:
        """Is this visible action allowed right now?

        The guardrails hold the caps — how many follows a day, how many
        unfollows. Every visible action goes through them, so no command
        can push the account past the budget.
        """
        if self.guardrails is None:
            return True
        decision = self.guardrails.check_action(kind, target=target)
        if not decision.allowed:
            log.info("skipped %s on %s: %s", kind, target, decision.reason)
            return False
        return True

    def _record(self, kind: str, target: str, detail: str = "") -> None:
        """Write an action to the audit trail and the counters."""
        if self.guardrails is not None:
            try:
                self.guardrails.record_action(kind, target=target, detail=detail)
            except Exception:  # noqa: BLE001
                pass
        if self.store is not None:
            try:
                self.store.record_action(kind, target=target, detail=detail)
            except Exception:  # noqa: BLE001
                pass

    def _autoflag(self, name: str, default: bool = False) -> bool:
        if self.store is None:
            return default
        raw = self.store.kv_get(f"auto:{name}")
        if raw is None:
            return default
        return str(raw).lower() in ("1", "true", "on", "yes")

    def _set_autoflag(self, name: str, value: bool) -> None:
        if self.store is not None:
            self.store.kv_set(f"auto:{name}", "on" if value else "off")

    def _target_user(self, args: list[str], index: int = 0) -> str:
        if len(args) <= index:
            raise CommandError("which account? Try /help for the list of commands.")
        return str(args[index]).lstrip("@")

    @staticmethod
    def _short(text: str, size: int = 60) -> str:
        text = " ".join((text or "").split())
        return text if len(text) <= size else text[: size - 1] + "…"

    # ------------------------------------------------------- graph options
    def _options(self, args: list[str]) -> dict[str, Any]:
        """Parse the flags of a list command.

        ``--sort oldest``    the order of the list
        ``--limit 100``      how many of them
        ``--skip private``   what to leave out
        ``--only verified``  what to keep
        ``--min 1000``       the smallest account that counts as active
        ``--dry``            show it, do not do it
        ``--confirm``        really do it
        """
        opts: dict[str, Any] = {
            "sort": "",
            "limit": 0,
            "skip": set(),
            "only": set(),
            "min": 0,
            "dry": False,
            "confirm": False,
        }
        args = list(args or [])
        i = 0
        while i < len(args):
            arg = str(args[i])
            if not arg.startswith("--"):
                # A bare "dry" is a rehearsal — that is how it has always
                # been typed in the chat.
                if arg.strip().lower() in ("dry", "rehearse", "preview"):
                    opts["dry"] = True
                i += 1
                continue
            name, _, value = arg[2:].partition("=")
            name = name.strip().lower()
            if not value:
                if i + 1 < len(args) and not str(args[i + 1]).startswith("--"):
                    value = str(args[i + 1])
                    i += 1
            value = value.strip().lower()
            if name in ("sort", "order"):
                opts["sort"] = value
            elif name in ("limit", "count", "n"):
                opts["limit"] = int(value) if value.isdigit() else 0
            elif name == "skip":
                opts["skip"].update(v for v in value.split(",") if v)
            elif name == "only":
                opts["only"].update(v for v in value.split(",") if v)
            elif name in ("min", "min-followers"):
                opts["min"] = int(value) if value.isdigit() else 0
            elif name in ("dry", "dry-run", "rehearse", "preview", "plan"):
                opts["dry"] = True
            elif name in ("yes", "force", "confirm"):
                opts["confirm"] = True
            i += 1
        return opts

    def _whitelist(self) -> set[str]:
        """The accounts that are never removed."""
        names = {
            name.strip().lstrip("@").lower()
            for name in self._str("unfollow.whitelist", "").split(",")
            if name.strip()
        }
        if self.store is not None:
            try:
                extra = self.store.kv_get("unfollow:whitelist", "") or ""
            except Exception:  # noqa: BLE001
                extra = ""
            names.update(
                name.strip().lstrip("@").lower()
                for name in str(extra).split(",")
                if name.strip()
            )
        return names

    def _filter_rows(self, rows: list[dict], opts: dict[str, Any]) -> list[dict]:
        """The whitelist and the ``--skip`` / ``--only`` filters."""
        whitelist = self._whitelist()
        skip_verified = self._flag("unfollow.skip_verified", False) or (
            "verified" in opts["skip"]
        )
        skip_private = self._flag("unfollow.skip_private", False) or (
            "private" in opts["skip"]
        )
        only_verified = "verified" in opts["only"]
        only_private = "private" in opts["only"]
        minimum = int(opts.get("min") or 0)

        out: list[dict] = []
        for row in rows:
            name = str(row.get("username") or "")
            if name and name.lower() in whitelist:
                continue
            verified = bool(row.get("is_verified"))
            private = bool(row.get("is_private"))
            if only_verified and not verified:
                continue
            if only_private and not private:
                continue
            if skip_verified and verified:
                continue
            if skip_private and private:
                continue
            if minimum:
                followers = int(row.get("follower_count") or 0)
                if followers and followers < minimum:
                    continue
            out.append(row)
        return out

    @staticmethod
    def _rank(row: dict) -> int:
        """Where in the following list this account sits (0 = most recent)."""
        try:
            return int(row.get("following_rank"))
        except (TypeError, ValueError):
            return -1

    def _sort_rows(self, rows: list[dict], opts: dict[str, Any]) -> list[dict]:
        """Order the list the way it was asked for.

        ``oldest`` is the interesting one. Instagram hands the following
        list back newest-first, so the *end* of it is the accounts you
        followed longest ago — and those are the ones that turned out not
        to follow back. That order costs nothing: the position is already
        in the list, no extra request is needed.
        """
        key = str(opts.get("sort") or "").lower()
        if key == "name":
            return sorted(rows, key=lambda r: str(r.get("username") or "").lower())
        if key == "newest":
            return sorted(
                rows,
                key=lambda r: (
                    self._rank(r) if self._rank(r) >= 0 else 10**9,
                    str(r.get("username") or ""),
                ),
            )
        if key == "oldest":
            return sorted(
                rows,
                key=lambda r: (
                    -self._rank(r) if self._rank(r) >= 0 else 10**9,
                    str(r.get("username") or ""),
                ),
            )
        if key == "random":
            out = list(rows)
            random.shuffle(out)
            return out
        return sorted(rows, key=lambda r: str(r.get("username") or "").lower())

    # ----------------------------------------------------------- registration
    def _register_all(self) -> None:
        self._register_meta()
        self._register_graph()
        self._register_following()
        self._register_unfollowing()
        self._register_suggestions()
        self._register_guards()

    # ----------------------------------------------------------------- meta
    def _register_meta(self) -> None:
        @self.register("help", "show this list")
        def _help(args, thread):
            groups = {
                "the graph": ("scan", "followers", "following", "mutuals", "fans", "nonfollowers"),
                "following": ("follow", "unfollow", "followback", "followrequests", "approve", "decline"),
                "finding people": ("suggestions", "autofollow", "steal"),
                "cleaning up": ("unfollowers", "unfollowall"),
                "the bot": ("status", "whoami", "health", "ping", "engine", "risk", "caps", "jobs", "quiet"),
            }
            lines = ["this bot only follows and unfollows:", ""]
            for title, names in groups.items():
                lines.append(f"{title}:")
                for name in names:
                    if name in self._commands or name in self._long:
                        lines.append(f"  /{name:14s} {self._help_of(name)}")
                lines.append("")
            lines.append("Send a command in this same chat.")
            return "\n".join(lines)

        @self.register("whoami", "the account this bot is running as")
        def _whoami(args, thread):
            me = self.client.whoami()
            return (
                f"@{me.username} ({me.full_name})\n"
                f"{me.follower_count} followers · {me.following_count} following"
            )

        @self.register("status", "session, counters and what the bot is doing")
        def _status(args, thread):
            lines = [f"uptime: {int(time.time() - self.started_at)}s"]
            if self.session is not None:
                try:
                    status = self.session.status()
                    lines.append(f"session: {'ok' if status.ok else 'dead'} · {status.detail}")
                except Exception:  # noqa: BLE001
                    pass
            if self.store is not None:
                try:
                    counts = self.store.connection_counts()
                    lines.append(
                        f"graph: {counts.get('followers', 0)} followers · "
                        f"{counts.get('following', 0)} following"
                    )
                except Exception:  # noqa: BLE001
                    pass
            if self.guardrails is not None:
                try:
                    stats = self.guardrails.action_stats()
                    lines.append(
                        f"today: {stats.get('follow', 0)} follows · "
                        f"{stats.get('unfollow', 0)} unfollows"
                    )
                except Exception:  # noqa: BLE001
                    pass
            lines.append(f"engine: {self.scanner.engine.engine()}")
            return "\n".join(lines)

        @self.register("health", "check the session and the API round trip")
        def _health(args, thread):
            started = time.time()
            health = self.client.health()
            ms = int((time.time() - started) * 1000)
            return (
                f"✅ {health.get('username', '?')} · {health.get('transport', '?')} · "
                f"{ms} ms"
            )

        @self.register("ping", "how long Instagram takes to answer")
        def _ping(args, thread):
            started = time.time()
            try:
                self.client.whoami()
            except Exception as exc:  # noqa: BLE001
                return f"❌ {type(exc).__name__}: {exc}"
            return f"🏓 {int((time.time() - started) * 1000)} ms"

        @self.register("engine", "which engine is working and how fast it is")
        def _engine(args, thread):
            engine = self.scanner.engine
            binary = engine.binary()
            lines = [
                f"engine    : {engine.engine()}",
                f"binary    : {binary or 'not built — Python is doing the work'}",
                f"page size : {self._num('speed.page_size', 200)}",
                f"parallel  : {self._num('speed.commands_parallel', 16)}",
            ]
            probe = engine.probe()
            if probe.get("ok"):
                lines.append(f"ops       : {', '.join(probe.get('ops') or [])}")
            else:
                lines.append(f"probe     : {probe.get('error')}")
            return "\n".join(lines)

        @self.register("risk", "the risk dashboard: budget, safe mode, warm-up")
        def _risk(args, thread):
            if self.risk is None:
                return "the risk guard is not attached"
            score = self.risk.score()
            lines = [f"{key}: {value}" for key, value in score.items()]
            return "\n".join(lines)

        @self.register("caps", "how much of today's budget is used")
        def _caps(args, thread):
            if self.guardrails is None:
                return "the guardrails are not attached"
            stats = self.guardrails.action_stats()
            lines = [f"{key:10s} {value}" for key, value in stats.items()]
            return "\n".join(lines)

        @self.register("jobs", "the background jobs that are running")
        def _jobs(args, thread):
            if self.jobs is None:
                return "no job runner is attached"
            jobs = self.jobs.list()
            if not jobs:
                return "no jobs are running"
            return "\n".join(job.line() for job in jobs)

        @self.register("tasks", "the task queue")
        def _tasks(args, thread):
            if self.store is None:
                return "no store attached"
            tasks = self.store.list_tasks(20)
            if not tasks:
                return "the queue is empty"
            return "\n".join(
                f"#{row['id']} {row['kind']} · {row['status']}" for row in tasks
            )

        @self.register("cancel", "cancel a running job: /cancel <id>")
        def _cancel(args, thread):
            if not args:
                raise CommandError("which job? /jobs shows them.")
            job_id = int(args[0]) if str(args[0]).isdigit() else 0
            if self.jobs is not None and self.jobs.cancel(job_id):
                return f"🛑 job #{job_id} cancelled"
            if self.store is not None and self.store.cancel_task(job_id):
                return f"🛑 task #{job_id} cancelled"
            return f"there is no job #{job_id}"

        @self.register("quiet", "no visible actions for a while: /quiet <minutes>")
        def _quiet(args, thread):
            minutes = int(args[0]) if args and str(args[0]).isdigit() else 0
            if self.store is None:
                raise CommandError("no store attached")
            if minutes <= 0:
                self.store.kv_set("quiet_until", "0")
                return "🔊 the bot is allowed to act again"
            self.store.kv_set("quiet_until", str(time.time() + minutes * 60))
            return f"🔇 quiet for {minutes} minute(s)"

    # ---------------------------------------------------------------- graph
    def _register_graph(self) -> None:
        @self.register_long("scan", "read every follower and following: /scan")
        def _scan(args, thread, progress=None):
            summary = self.scanner.scan(kinds=("followers", "following"), progress=progress)
            lists = summary.get("lists", {})
            parts = []
            for kind, result in lists.items():
                mark = "✅" if result.get("ok") else "❌"
                expected = result.get("expected") or 0
                count = result.get("count", 0)
                if expected and count and abs(expected - count) > max(10, int(expected * 0.05)):
                    parts.append(f"{mark} {kind}: {count} of {expected} (Instagram hides some)")
                else:
                    parts.append(f"{mark} {kind}: {count} in {result.get('elapsed_ms', 0)} ms")
            lines = ["the picture is taken:", *parts]
            if not summary.get("ok", True):
                errors = [
                    f"{kind}: {result.get('error')}"
                    for kind, result in lists.items()
                    if not result.get("ok") and result.get("error")
                ]
                if errors:
                    lines.append("⚠️ " + "; ".join(errors))
            for warning in summary.get("warnings", []) or []:
                lines.append("⚠️ " + warning)
            if "diff" in summary:
                lines.append(
                    f"non-followers: {summary.get('nonfollowers', 0)} · "
                    f"mutuals: {summary.get('mutuals', 0)} · "
                    f"fans: {summary.get('fans', 0)}"
                )
            lines.append(f"engine: {summary.get('engine')} · {summary.get('elapsed_ms', 0)} ms")
            lines.append(f"kept in: {summary.get('folder')}")
            return "\n".join(lines)

        @self.register("followers", "every follower: /followers [user] [n|all]")
        def _followers(args, thread):
            user, limit = self._user_and_limit(args)
            if not user:
                user = self.client.whoami().username
            people = self.client.connections("followers", user, limit)
            if not people:
                return "no followers to show"
            self._dump("followers", user, people)
            names = [p.username for p in people]
            lines = [f"{len(people)} followers of @{user}:"]
            lines += [f"@{n}" for n in names[:60]]
            if len(names) > 60:
                lines.append(f"… and {len(names) - 60} more")
            return self._with_json("\n".join(lines), names, f"followers_{user}")

        @self.register("following", "everyone you follow: /following [user] [n|all]")
        def _following(args, thread):
            user, limit = self._user_and_limit(args)
            if not user:
                user = self.client.whoami().username
            people = self.client.connections("following", user, limit)
            if not people:
                return "not following anyone"
            self._dump("following", user, people)
            names = [p.username for p in people]
            lines = [f"{len(people)} accounts @{user} follows:"]
            lines += [f"@{n}" for n in names[:60]]
            if len(names) > 60:
                lines.append(f"… and {len(names) - 60} more")
            return self._with_json("\n".join(lines), names, f"following_{user}")

        @self.register("profile", "read a profile: /profile @user")
        def _profile(args, thread):
            user = self._target_user(args)
            p = self.client.profile(user)
            return (
                f"@{p.username} ({p.full_name})\n"
                f"{p.follower_count} followers · {p.following_count} following · {p.media_count} posts\n"
                f"{self._short(p.biography, 200)}"
            )

        @self.register("mutuals", "who follows you and you follow back")
        def _mutuals(args, thread):
            rows = self._graph("mutuals")
            if not rows:
                return "no mutuals — you follow nobody who follows back"
            names = [str(r.get("username") or r.get("pk")) for r in rows]
            limit = self._limit(args) or 40
            lines = [f"{len(rows)} accounts follow you and you follow back:"]
            lines += [f"@{n}" for n in names[:limit]]
            if len(names) > limit:
                lines.append(f"… and {len(names) - limit} more")
            return self._with_json("\n".join(lines), names, "mutuals")

        @self.register("fans", "the people who follow you that you do not follow back")
        def _fans(args, thread):
            rows = self._graph("fans")
            if not rows:
                return "you follow everybody who follows you"
            limit = self._limit(args) or 40
            names = [str(r.get("username") or r.get("pk")) for r in rows]
            lines = [f"{len(rows)} people follow you but you do not follow back:"]
            lines += [f"@{n}" for n in names[:limit]]
            if len(names) > limit:
                lines.append(f"… and {len(names) - limit} more")
            return self._with_json("\n".join(lines), names, "fans")

        @self.register("nonfollowers", "the people you follow that do not follow back")
        def _nonfollowers(args, thread):
            """The list, in an order you asked for.

            ``/nonfollowers --sort oldest`` puts the accounts you followed
            longest ago first — the ones most likely to have stopped
            following back.
            """
            opts = self._options(args)
            rows = self._graph("nonfollowers")
            rows = self._filter_rows(rows, opts)
            if not rows:
                return "everyone you follow follows you back"

            rows = self._sort_rows(rows, opts)
            limit = opts["limit"] or 40
            names = [str(row.get("username") or row.get("pk")) for row in rows]
            lines = [f"{len(rows)} people you follow do not follow you back:"]
            for name in names[:limit]:
                lines.append(f"@{name}")
            if len(names) > limit:
                lines.append(f"… and {len(names) - limit} more")
            lines.append("/unfollowers removes them")
            return self._with_json("\n".join(lines), names, "nonfollowers")

    # ------------------------------------------------------------- following
    def _register_following(self) -> None:
        @self.register("follow", "follow someone: /follow @user")
        def _follow(args, thread):
            if not self._flag("follow.enabled", True):
                raise CommandError("following is switched off (follow.enabled is false)")
            user = self._target_user(args)
            if not self._allowed("follow", user):
                return "⏳ the daily follow budget is used up"
            ok = self.client.follow(user)
            if ok:
                self._record("follow", user)
                return f"✅ following @{user}"
            return f"❌ could not follow @{user}"

        @self.register("unfollow", "unfollow someone: /unfollow @user")
        def _unfollow(args, thread):
            if not self._flag("unfollow.enabled", True):
                raise CommandError("unfollowing is switched off (unfollow.enabled is false)")
            user = self._target_user(args)
            if not self._allowed("unfollow", user):
                return "⏳ the daily unfollow budget is used up"
            ok = self.client.unfollow(user)
            if ok:
                self._record("unfollow", user)
                return f"✅ unfollowed @{user}"
            return f"❌ could not unfollow @{user}"

        @self.register("followback", "follow the people who followed you")
        def _followback(args, thread):
            me = self.client.whoami()
            followers = {p.username for p in self.client.connections("followers", me.username, 0)}
            following = {p.username for p in self.client.connections("following", me.username, 0)}
            targets = sorted(followers - following)
            if not targets:
                return "nobody new to follow back"
            limit = self._limit(args) or len(targets)
            targets = targets[:limit]
            done: list[str] = []
            for name in targets:
                if not self._allowed("follow", name):
                    continue
                if self.client.follow(name):
                    self._record("follow", name)
                    done.append(name)
                time.sleep(human_gap(0.4, 1.2))
            if not done:
                return "nothing new to follow back (the daily cap may be reached)"
            return "✅ followed back: " + ", ".join(f"@{n}" for n in done)

        @self.register("followrequests", "the accounts waiting to follow you")
        def _followrequests(args, thread):
            people = self.client.follow_requests(20)
            if not people:
                return "nobody is waiting for a follow request"
            names = [p.username for p in people]
            lines = [f"{len(names)} accounts are waiting to follow you:"]
            lines += [f"@{n}" for n in names[:40]]
            return self._with_json("\n".join(lines), names, "follow_requests")

        @self.register("approve", "accept a follow request: /approve @user")
        def _approve(args, thread):
            user = self._target_user(args)
            ok = self.client.approve_follow_request(user)
            return f"✅ @{user} can follow you now" if ok else f"❌ could not approve @{user}"

        @self.register("decline", "refuse a follow request: /decline @user")
        def _decline(args, thread):
            user = self._target_user(args)
            ok = self.client.decline_follow_request(user)
            return f"🚫 refused @{user}" if ok else f"❌ could not refuse @{user}"

    # ----------------------------------------------------------- unfollowing
    def _register_unfollowing(self) -> None:
        @self.register_long(
            "unfollowers",
            "unfollow every non-follower now. Add 'dry' to only preview.",
        )
        def _unfollowers(args, thread, progress=None):
            """Remove every account that does not follow back.

            Four things make this safe and four make it quick:

            * the picture is taken again first, so the list is not from
              yesterday;
            * the order is shuffled, because a person does not unfollow
              in alphabetical order;
            * the removals go through the fast engine, which does them in
              parallel instead of one request at a time;
            * the removals are spread out, with a longer pause every so
              often, so the rhythm of the account stays human.
            """
            opts = self._options(args)
            if not self._flag("unfollow.enabled", True):
                raise CommandError("removing accounts is switched off (unfollow.enabled is false)")
            if self.risk is not None and self.risk.in_safe_mode():
                raise CommandError(f"the bot is in safe mode ({self.risk.state.safe_reason})")

            # 1. Always refresh the graph so the list is current.
            if progress is not None:
                progress("taking a fresh picture of the account…")
            summary: dict = {}
            try:
                summary = self.scanner.scan(
                    kinds=("followers", "following"), progress=progress
                ) or {}
            except Exception as exc:  # noqa: BLE001
                log.warning("pre-unfollow scan failed (using last graph): %s", exc)

            # A picture that is not the whole truth is not a picture.
            self._require_the_truth(summary)

            rows = self._graph("nonfollowers")
            rows = self._filter_rows(rows, opts)
            if not rows:
                return "there is nobody to remove — the graph is clean"

            limit = opts["limit"] or self._num("unfollow.limit", 0)
            if opts["sort"]:
                rows = self._sort_rows(rows, opts)
            else:
                # A person does not unfollow in alphabetical order.
                random.shuffle(rows)
            if limit:
                rows = rows[:limit]

            return self._unfollow_batch(rows, opts, progress, label="non-followers")

        @self.register_long(
            "unfollowall",
            "unfollow everyone you follow. Add 'confirm' to really do it.",
        )
        def _unfollowall(args, thread, progress=None):
            """Remove *everybody* you follow.

            This is the destructive one, so it asks twice. The first
            answer is a preview: who would be removed and how many. The
            second one — ``/unfollowall confirm`` — does it.

            The whitelist still applies, and so do the daily caps.
            """
            opts = self._options(args)
            if not self._flag("unfollow.enabled", True):
                raise CommandError("removing accounts is switched off (unfollow.enabled is false)")
            if not self._flag("unfollow.all_enabled", True):
                raise CommandError(
                    "unfollowing everybody is switched off (unfollow.all_enabled is false)"
                )
            if self.risk is not None and self.risk.in_safe_mode():
                raise CommandError(f"the bot is in safe mode ({self.risk.state.safe_reason})")

            confirmed = opts["confirm"] or any(
                str(a).lower() in ("confirm", "yes", "do") for a in args
            )
            if not confirmed:
                # The preview also needs the fresh list to be honest.
                if progress is not None:
                    progress("taking a fresh picture of the account…")
                summary: dict = {}
                try:
                    summary = self.scanner.scan(
                        kinds=("followers", "following"), progress=progress
                    ) or {}
                except Exception as exc:  # noqa: BLE001
                    log.warning("pre-unfollow scan failed (using last graph): %s", exc)
                self._require_the_truth(summary)

                rows = self._filter_rows(self._graph("following"), opts)
                limit = opts["limit"] or self._num("unfollow.all_limit", 0)
                if limit:
                    rows = rows[:limit]
                names = [str(r.get("username") or r.get("pk")) for r in rows]
                lines = [
                    f"⚠️ this would unfollow everybody — {len(names)} account(s).",
                    "",
                    *[f"@{n}" for n in names[:30]],
                ]
                if len(names) > 30:
                    lines.append(f"… and {len(names) - 30} more")
                lines.append("")
                lines.append("send  /unfollowall confirm  to do it for real.")
                return self._with_json("\n".join(lines), names, "unfollowall_preview")

            # The action trusts the picture the preview took, so that
            # picture has to be one that was whole.
            self._require_a_whole_graph()
            rows = self._filter_rows(self._graph("following"), opts)
            limit = opts["limit"] or self._num("unfollow.all_limit", 0)
            if limit:
                rows = rows[:limit]
            if not rows:
                return "you are not following anybody"
            random.shuffle(rows)
            return self._unfollow_batch(rows, opts, progress, label="everybody")

    # ---------------------------------------------------------- the truth
    def _require_the_truth(self, summary: dict | None) -> None:
        """Refuse to act on a picture that is not the whole truth.

        Instagram answers a request it does not trust with an empty list
        and no error at all. A graph that suddenly has no followers in it
        says "everybody you follow does not follow you back", and the bot
        would then unfollow all of them - on Instagram's word, not on the
        account's. So a scan that did not come back whole stops here,
        before a single request is sent.
        """
        summary = summary or {}
        lists = summary.get("lists") or {}
        if lists:
            for kind, result in lists.items():
                if not result.get("ok") or not result.get("complete", True):
                    raise CommandError(
                        f"the {kind} list came back with {result.get('count', 0)} of "
                        f"{result.get('expected', 0)} - Instagram is not answering "
                        "properly, so nobody is removed"
                    )
            if "diff" not in summary:
                raise CommandError(
                    "the picture is not complete - nobody is removed"
                )
            return
        # The scan did not even finish. The stored graph is only good
        # enough if it is whole and it was taken recently.
        self._require_a_whole_graph()

    def _require_a_whole_graph(self) -> None:
        """The last scan has to have been the whole list, and it has to be fresh."""
        if self.store is None:
            return
        max_age = self._num("unfollow.max_graph_age_minutes", 60) or 60
        for kind in ("followers", "following"):
            row = self.store.last_scan(kind)
            if not row:
                raise CommandError(
                    f"there is no {kind} list yet - run /scan first, "
                    "and nobody is removed"
                )
            if not int(row.get("complete") or 0):
                raise CommandError(
                    f"the last {kind} scan was not the whole list - "
                    "run /scan first, and nobody is removed"
                )
            ts = float(row.get("ts") or 0)
            if ts and max_age and (time.time() - ts) > max_age * 60:
                raise CommandError(
                    f"the last {kind} scan is old - run /scan first, "
                    "and nobody is removed"
                )

    def _unfollow_batch(self, rows: list[dict], opts: dict[str, Any], progress, label: str) -> str:
        """Unfollow a list of accounts, through the fast engine.

        The engine does the removals in parallel — that is the difference
        between a cleanup that takes four minutes and one that takes
        twenty seconds. The gaps between them still come back between the
        batches, so the rhythm of the account stays human.
        """
        dry = opts["dry"] or self._flag("unfollow.dry_run", False)
        names = [str(row.get("username") or row.get("pk")) for row in rows]
        if dry:
            lines = [
                f"🧪 dry-run — {len(rows)} account(s) would be unfollowed:",
                *[f"@{n}" for n in names[:40]],
            ]
            if len(names) > 40:
                lines.append(f"… and {len(names) - 40} more")
            lines.append("send the same command without 'dry' to do it for real")
            return self._with_json("\n".join(lines), names, "unfollow_dry")

        # The accounts that are never removed.
        whitelist = self._whitelist()
        rows = [r for r in rows if str(r.get("username") or "").lower() not in whitelist]
        if not rows:
            return "everybody on the list is on the whitelist — nothing to do"

        targets: list[str] = []
        skipped: list[str] = []
        for row in rows:
            pk = str(row.get("pk") or "")
            name = str(row.get("username") or pk)
            if not pk:
                skipped.append(f"@{name} (no id)")
                continue
            if not self._allowed("unfollow", name):
                skipped.append(f"@{name} (the daily budget is used up)")
                continue
            targets.append(pk)

        if not targets:
            return "nothing was removed — the daily budget is used up"

        gap_min = float(self._num("unfollow.gap_min", 2) or 0)
        gap_max = float(self._num("unfollow.gap_max", 5) or 0)
        concurrency = max(1, self._num("unfollow.concurrency", 4) or 4)
        delay_ms = int(min(gap_min, gap_max) * 1000)

        if progress is not None:
            progress(f"unfollowing {len(targets)} account(s)…")

        engine = self.scanner.engine
        result = engine.unfollow(targets, delay_ms=delay_ms, concurrency=concurrency)

        done = int(result.get("done") or 0)
        failed = list(result.get("failed") or [])
        failed_ids = {str(f).split(":")[0] for f in failed}
        by_pk = {str(r.get("pk") or ""): str(r.get("username") or r.get("pk")) for r in rows}

        # Write the audit trail.
        for pk in targets:
            if pk in failed_ids:
                continue
            self._record("unfollow", by_pk.get(pk, pk), detail=label)

        lines = [f"✅ unfollowed {done} / {len(targets)} account(s) ({label})"]
        if skipped:
            lines.append(f"🙂 {len(skipped)} left alone: " + ", ".join(skipped[:10]))
            if len(skipped) > 10:
                lines.append(f"… and {len(skipped) - 10} more")
        if failed:
            lines.append(f"⚠️  {len(failed)} refused by Instagram: " + ", ".join(failed[:10]))
            if len(failed) > 10:
                lines.append(f"… and {len(failed) - 10} more")
        return self._with_json(
            "\n".join(lines),
            {"done": [by_pk.get(pk, pk) for pk in targets if pk not in failed_ids], "failed": failed},
            "unfollow_done",
        )

    # ------------------------------------------------------------ suggestions
    def _register_suggestions(self) -> None:
        @self.register("suggestions", "the accounts Instagram suggests: /suggestions [n]")
        def _suggestions(args, thread):
            people = self.client.suggestions(amount=self._limit(args) or 50, force=True)
            if not people:
                return (
                    "Instagram did not hand over a suggestion list. "
                    "Try again later — the endpoint refuses some accounts."
                )
            names = [p.username for p in people]
            lines = [f"{len(names)} accounts Instagram suggests:"]
            lines += [f"@{n}" for n in names[:50]]
            if len(names) > 50:
                lines.append(f"… and {len(names) - 50} more")
            lines.append("/steal @user follows somebody else's followers instead")
            return self._with_json("\n".join(lines), names, "suggestions")

        @self.register("autofollow", "follow the suggestions by itself: /autofollow on|off|run|status")
        def _autofollow(args, thread):
            action = str(args[0]).lower() if args else "status"
            if action in ("on", "enable", "start"):
                self._set_autoflag("follow_suggestions", True)
                every = self._num("suggestions.every_seconds", 900)
                per = self._num("suggestions.follow_per_run", 10)
                return (
                    "🤖 automatic following is ON\n"
                    f"every {every} seconds, up to {per} account(s) per run.\n"
                    "/autofollow off turns it off again."
                )
            if action in ("off", "disable", "stop"):
                self._set_autoflag("follow_suggestions", False)
                return "🤖 automatic following is OFF"
            if action in ("run", "now"):
                return self.follow_suggestions_now()
            state = "ON" if self._autoflag("follow_suggestions") else "OFF"
            last = ""
            if self.store is not None:
                last = str(self.store.kv_get("suggestions:last_run", "") or "")
            lines = [
                f"🤖 automatic following is {state}",
                f"every {self._num('suggestions.every_seconds', 900)} seconds, "
                f"up to {self._num('suggestions.follow_per_run', 10)} per run",
            ]
            if last:
                lines.append(f"last run: {last}")
            return "\n".join(lines)

        @self.register_long(
            "steal",
            "follow another account's followers: /steal @user [n] [--min 1000]",
        )
        def _steal(args, thread, progress=None):
            """Follow the accounts that follow somebody else.

            This is the "active followers" command: it reads another
            account's follower list, keeps the accounts that look alive
            (public, not spam, big enough to be worth following) and
            follows them.

            The accounts you already follow are never touched, and the
            whitelist is honoured.
            """
            opts = self._options(args)
            if not self._flag("steal.enabled", True):
                raise CommandError("following other accounts' followers is switched off (steal.enabled is false)")
            user = ""
            for arg in args:
                if not str(arg).startswith("--") and not self._is_count(arg):
                    user = str(arg).lstrip("@")
                    break
            if not user:
                raise CommandError("whose followers? /steal @someone")

            limit = opts["limit"] or self._num("steal.limit", 50)
            if progress is not None:
                progress(f"reading the followers of @{user}…")

            try:
                people = self.client.connections("followers", user, limit)
            except Exception as exc:  # noqa: BLE001
                raise CommandError(f"could not read @{user}'s followers: {exc}") from exc
            if not people:
                return f"@{user} has no followers the bot can see"

            # The accounts we already follow — never twice.
            mine = set()
            try:
                mine = {p.username.lower() for p in self.client.connections("following", "", 0)}
            except Exception:  # noqa: BLE001
                mine = set()
            if not mine:
                try:
                    rows = self._graph("following")
                    mine = {str(r.get("username") or "").lower() for r in rows}
                except Exception:  # noqa: BLE001
                    mine = set()

            whitelist = self._whitelist()
            minimum = int(opts.get("min") or self._num("steal.min_followers", 0))
            skip_private = self._flag("steal.skip_private", True) or "private" in opts["skip"]
            skip_verified = self._flag("steal.skip_verified", False) or "verified" in opts["skip"]

            candidates = []
            for person in people:
                name = (person.username or "").lower()
                if not name:
                    continue
                if name in mine or name in whitelist:
                    continue
                if skip_private and person.is_private:
                    continue
                if skip_verified and person.is_verified:
                    continue
                candidates.append(person)

            # The "active" part: accounts with a real audience. The size is
            # one request per account, so it is only done when it is asked
            # for.
            if minimum:
                if progress is not None:
                    progress(f"checking the size of {len(candidates)} account(s)…")

                def size(person):
                    try:
                        profile = self.client.profile(person.username)
                        return person, int(profile.follower_count or 0)
                    except Exception:  # noqa: BLE001
                        return person, 0

                sized = self._parallel(candidates, size, workers=8)
                candidates = [p for p, count in sized if count >= minimum]

            candidates = candidates[: limit or len(candidates)]
            if not candidates:
                return "nobody in that list is worth following"

            names = [p.username for p in candidates]
            if opts["dry"]:
                lines = [
                    f"🧪 dry-run — {len(names)} account(s) would be followed:",
                    *[f"@{n}" for n in names[:40]],
                ]
                if len(names) > 40:
                    lines.append(f"… and {len(names) - 40} more")
                return self._with_json("\n".join(lines), names, "steal_dry")

            if progress is not None:
                progress(f"following {len(names)} account(s)…")
            result = self._follow_batch(
                [(p.user_id, p.username) for p in candidates],
                progress=progress,
                detail="steal",
            )
            return result

    def follow_suggestions_now(self) -> str:
        """Follow a few of the accounts Instagram suggests. Right now.

        The automatic run and the manual ``/autofollow run`` come through
        here, so they behave exactly the same way.
        """
        per = self._num("suggestions.follow_per_run", 10)
        people = self.client.suggestions(amount=per * 3, force=True)
        if not people:
            return "Instagram did not hand over a suggestion list right now"
        mine = set()
        try:
            rows = self._graph("following")
            mine = {str(r.get("username") or "").lower() for r in rows}
        except Exception:  # noqa: BLE001
            mine = set()
        fresh = [
            p
            for p in people
            if p.username and p.username.lower() not in mine
        ][:per]
        if not fresh:
            return "there is nothing new in the suggestion list"
        answer = self._follow_batch(
            [(p.user_id, p.username) for p in fresh],
            progress=None,
            detail="suggestions",
        )
        if self.store is not None:
            self.store.kv_set("suggestions:last_run", time.strftime("%Y-%m-%d %H:%M"))
        return answer

    def _follow_batch(self, targets: list[tuple[str, str]], progress=None, detail: str = "") -> str:
        """Follow a list of (id, username) pairs through the fast engine."""
        allowed: list[str] = []
        names: dict[str, str] = {}
        skipped: list[str] = []
        for pk, name in targets:
            if not pk:
                skipped.append(f"@{name} (no id)")
                continue
            if not self._allowed("follow", name):
                skipped.append(f"@{name} (the daily budget is used up)")
                continue
            allowed.append(pk)
            names[pk] = name
        if not allowed:
            return "nothing was followed — the daily budget is used up"

        gap_min = float(self._num("follow.gap_min", 2) or 0)
        gap_max = float(self._num("follow.gap_max", 5) or 0)
        concurrency = max(1, self._num("follow.concurrency", 3) or 3)
        delay_ms = int(min(gap_min, gap_max) * 1000)

        if progress is not None:
            progress(f"following {len(allowed)} account(s)…")

        result = self.scanner.engine.follow(allowed, delay_ms=delay_ms, concurrency=concurrency)
        done = int(result.get("done") or 0)
        failed = list(result.get("failed") or [])
        failed_ids = {str(f).split(":")[0] for f in failed}
        for pk in allowed:
            if pk in failed_ids:
                continue
            self._record("follow", names.get(pk, pk), detail=detail)

        lines = [f"✅ followed {done} / {len(allowed)} account(s)"]
        if skipped:
            lines.append(f"🙂 {len(skipped)} skipped: " + ", ".join(skipped[:10]))
        if failed:
            lines.append(f"⚠️  {len(failed)} refused: " + ", ".join(failed[:10]))
        return self._with_json(
            "\n".join(lines),
            {"done": [names.get(pk, pk) for pk in allowed if pk not in failed_ids], "failed": failed},
            "follow_done",
        )

    # ---------------------------------------------------------------- guards
    def _register_guards(self) -> None:
        @self.register("whitelist", "accounts that are never unfollowed: /whitelist add @user")
        def _whitelist(args, thread):
            action = str(args[0]).lower() if args else "list"
            stored = ""
            if self.store is not None:
                stored = str(self.store.kv_get("unfollow:whitelist", "") or "")
            names = [n for n in stored.split(",") if n.strip()]

            if action in ("list", "show"):
                if not names:
                    return "the whitelist is empty"
                return "never unfollowed: " + ", ".join(f"@{n}" for n in names)
            if action in ("add", "+"):
                if len(args) < 2:
                    raise CommandError("which account? /whitelist add @user")
                name = str(args[1]).lstrip("@")
                if name and name not in names:
                    names.append(name)
                if self.store is not None:
                    self.store.kv_set("unfollow:whitelist", ",".join(names))
                return f"🛡️ @{name} will never be unfollowed"
            if action in ("remove", "rm", "-"):
                if len(args) < 2:
                    raise CommandError("which account? /whitelist remove @user")
                name = str(args[1]).lstrip("@")
                names = [n for n in names if n.lower() != name.lower()]
                if self.store is not None:
                    self.store.kv_set("unfollow:whitelist", ",".join(names))
                return f"@{name} is back on the list"
            if action in ("clear", "reset"):
                if self.store is not None:
                    self.store.kv_set("unfollow:whitelist", "")
                return "the whitelist is empty again"
            raise CommandError("try: /whitelist list, add, remove, clear")
