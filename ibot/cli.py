"""The command line.

``igbot <command>`. Every command takes ``--root`` (the project folder) and
works the same whether it runs on your laptop or on a Render free instance.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
from pathlib import Path

from . import __version__
from . import log as log_module
from .auto import AutoFollower
from .bulk import Scanner
from .client.ig import ApiClient, InstagramError
from .commands import CommandRouter
from .config import load as load_config
from .dm import DMBot
from .guardrails import Guardrails
from .jobs import JobRunner
from .keepalive import KeepAlive
from .realtime import RealtimeBridge
from .risk import RiskGuard
from .scheduler import Scheduler
from .session import LoginError, SessionManager
from .store import Store

log = log_module.get(__name__)


# --------------------------------------------------------------------- setup
def _prepare(args) -> tuple:
    """Build the objects every command needs."""
    root = Path(args.root or os.environ.get("IGBOT_ROOT", ".")).expanduser().resolve()
    cfg = load_config(root)
    if getattr(args, "baseline", False):
        cfg.set("behaviour.baseline_only", True)
    if getattr(args, "poll", None):
        cfg.set("behaviour.poll_seconds", int(args.poll))

    log_module.setup(
        level=str(cfg.get("logging.level", "INFO")),
        logfile=str(cfg.resolve("logging.file")) if cfg.get("logging.file") else None,
    )
    store = Store(cfg.resolve("state.database"))
    guardrails = Guardrails(store, cfg)
    return cfg, store, guardrails


def _client(cfg, risk=None) -> tuple:
    """Open a session and return ``(session, api_client)``."""
    session = SessionManager(cfg)
    # The guard is attached before the first client is built, so a
    # rebuilt session keeps its budget as well.
    session.risk = risk
    api = session.open()
    if risk is not None:
        api.risk = risk
    return session, api


def _api_port(cfg, override: int | None = None) -> int:
    """The port the control API listens on.

    A platform that assigns the port hands it over in ``PORT``. Render
    does, and its health check probes that port — so the bot has to
    listen there, not on the number in the config file.
    """
    if override:
        return int(override)
    env = (os.environ.get("PORT") or "").strip()
    if env.isdigit():
        return int(env)
    try:
        return int(cfg.get("api.port", 8000) or 8000)
    except (TypeError, ValueError):
        return 8000


def _wait_for_session(session, gap: float, stopping: dict):
    """Wait until a session can be opened.

    Instagram revoking the cookie must not take the service down: the
    bot waits for a fresh one instead, and the health endpoint keeps
    answering meanwhile.
    """
    while not stopping["flag"]:
        try:
            api = session.open()
            if api is not None:
                return api
        except LoginError as exc:
            session.mark_dead(str(exc))
            print(f"🔒 {exc}")
            print(f"   waiting {int(gap)}s for a fresh cookie")
        except Exception as exc:  # noqa: BLE001
            # A network hiccup is not a dead session — it is just a bad
            # moment. Try again.
            log.error("could not log in: %s", exc)
        # The wait is cut into slices so a stop signal is not held up
        # for a quarter of an hour.
        deadline = time.time() + gap
        while time.time() < deadline and not stopping["flag"]:
            time.sleep(min(2.0, max(0.0, deadline - time.time())))
    return None


def _rebuild(risk=None) -> bool:
    """Try to build the session again. True when it worked."""
    session = _session_holder.get("session")
    if session is None:
        return False
    try:
        session.rebuild()
    except LoginError as exc:
        log.error("could not log in again: %s", exc)
        return False
    except Exception as exc:  # noqa: BLE001
        log.error("could not log in again: %s", exc)
        return False
    print("🔄 the session is back")
    return True


_session_holder: dict = {}


def _short(text: str, size: int = 70) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= size else text[: size - 1] + "…"


# ------------------------------------------------------------------ commands
def cmd_login(args) -> int:
    cfg, store, *_ = _prepare(args)
    if args.sessionid:
        os.environ["IGBOT_SESSIONID"] = args.sessionid
    if args.cookie_file:
        cfg.set("account.cookies_file", args.cookie_file)
    if args.password:
        os.environ["IGBOT_PASSWORD"] = args.password
    if args.username:
        cfg.set("account.username", args.username)

    session = SessionManager(cfg)
    try:
        api = session.open()
    except LoginError as exc:
        print(f"❌ {exc}")
        return 1
    me = api.whoami()
    st = session.status()
    print(f"✅ logged in as @{me.username} ({me.full_name})")
    print(f"   method: {st.mode}")
    print(f"   session saved to: {session.settings_path}")
    api.close()
    return 0


def cmd_doctor(args) -> int:
    """Check the session, the API and the graph."""
    cfg, store, guardrails = _prepare(args)

    session = SessionManager(cfg)
    print("== session ==")
    try:
        api = session.open()
    except LoginError as exc:
        print(f"❌ {exc}")
        return 1
    me = api.whoami()
    print(f"✅ @{me.username} ({me.full_name})")
    print(f"   followers: {me.follower_count} · following: {me.following_count}")

    print("\n== engine ==")
    engine = Scanner(api, store, cfg).engine
    print(f"   engine: {engine.engine()}")
    print(f"   binary: {engine.binary() or 'not built — Python is doing the work'}")

    print("\n== the graph ==")
    counts = store.connection_counts()
    print(f"   followers: {counts.get('followers', 0)}")
    print(f"   following: {counts.get('following', 0)}")
    print(f"   non-followers: {len(store.connections('nonfollowers'))}")

    api.close()
    return 0


def cmd_follow(args) -> int:
    cfg, store, guardrails = _prepare(args)
    session, api = _client(cfg)
    ok = api.follow(args.username)
    print(f"✅ following @{args.username}" if ok else f"❌ could not follow @{args.username}")
    api.close()
    return 0 if ok else 1


def cmd_unfollow(args) -> int:
    cfg, store, guardrails = _prepare(args)
    session, api = _client(cfg)
    ok = api.unfollow(args.username)
    print(f"✅ unfollowed @{args.username}" if ok else f"❌ could not unfollow @{args.username}")
    api.close()
    return 0 if ok else 1


def cmd_scan(args) -> int:
    """Read the whole follower and following graph."""
    cfg, store, guardrails = _prepare(args)
    session, api = _client(cfg)
    scanner = Scanner(api, store, cfg)
    summary = scanner.scan(kinds=("followers", "following"))
    for kind, result in summary.get("lists", {}).items():
        mark = "✅" if result.get("ok") else "❌"
        print(f"{mark} {kind}: {result.get('count')} in {result.get('elapsed_ms')} ms")
        if result.get("error"):
            print(f"   {result.get('error')}")
    print(
        f"non-followers: {summary.get('nonfollowers', 0)} · "
        f"mutuals: {summary.get('mutuals', 0)} · fans: {summary.get('fans', 0)}"
    )
    print(f"engine: {summary.get('engine')} · {summary.get('elapsed_ms')} ms")
    api.close()
    return 0


def cmd_suggest(args) -> int:
    """Show the accounts Instagram suggests."""
    cfg, store, guardrails = _prepare(args)
    session, api = _client(cfg)
    people = api.suggestions(amount=args.limit, force=True)
    if not people:
        print("Instagram did not hand over a suggestion list.")
    else:
        for person in people:
            print(f"@{person.username} · {person.full_name}")
        print(f"\n{len(people)} account(s).")
    api.close()
    return 0


def cmd_steal(args) -> int:
    """Follow another account's followers."""
    cfg, store, guardrails = _prepare(args)
    session, api = _client(cfg)
    people = api.connections("followers", args.username, args.limit)
    print(f"{len(people)} follower(s) of @{args.username}")
    for person in people[:20]:
        print(f"@{person.username} · {person.full_name}")
    api.close()
    return 0


def cmd_watch(args) -> int:
    cfg, store, guardrails = _prepare(args)
    risk = RiskGuard(cfg, store)
    session = SessionManager(cfg)
    # The guard is attached before the first client is built, so a rebuilt
    # session keeps its budget as well.
    session.risk = risk
    _session_holder["session"] = session

    stopping = {"flag": False}

    def _stop(signum, frame):  # noqa: ARG001
        stopping["flag"] = True

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    # The control API starts *before* the login. A revoked cookie must not
    # take the whole service down: the health endpoint is how the owner
    # finds out that a new cookie is needed, so it has to answer even when
    # the bot has nothing else to do.
    from .api import APIContext, serve, token_from_env

    port = _api_port(cfg)
    api_enabled = bool(cfg.get("api.enabled", False))
    # The task queue. The HTTP API hands a task to it, and the watch loop
    # picks it up on the next pass.
    scheduler = Scheduler(store, cfg)
    ctx = APIContext(
        cfg=cfg,
        store=store,
        scheduler=scheduler,
        guardrails=guardrails,
        token=token_from_env() if api_enabled else "",
        started_at=time.time(),
        session_state=session.health,
        session_install=session.install_cookie,
        log_file=cfg.resolve("logging.file") if cfg.get("logging.file") else None,
    )
    httpd = serve(ctx, port=port)
    import threading

    threading.Thread(target=httpd.serve_forever, name="api", daemon=True).start()
    if api_enabled:
        print(f"🌐 the control API is listening on port {port}")
    else:
        print(f"🩺 the health endpoint is listening on port {port} (the API is off)")

    keepalive = None
    if bool(cfg.get("keepalive.enabled", False)):
        host = cfg.get("keepalive.host", "127.0.0.1")
        url = str(cfg.get("keepalive.url", "") or "")
        if not url:
            # On Render the public URL is handed to us in the environment.
            external = os.environ.get("RENDER_EXTERNAL_URL", "").strip("/")
            url = f"https://{external}/api/health" if external else f"http://{host}:{port}/api/health"
        keepalive = KeepAlive(url, interval=int(cfg.get("keepalive.interval_seconds", 240) or 240))
        keepalive.start()

    # Log in. When Instagram has revoked the cookie the bot does not die:
    # it waits for a fresh one and says so on the health endpoint. A
    # container that exits is an outage; a container that waits is a
    # sentence in a log.
    dead_gap = float(cfg.get("session.dead_retry_gap_seconds", 900) or 900)
    api = _wait_for_session(session, dead_gap, stopping)
    if api is None:
        print("👋 stopped before the session was up")
        try:
            httpd.shutdown()
        except Exception:  # noqa: BLE001
            pass
        return 1

    # A revoked cookie can still log in — the login call only reads the
    # cookie. One real call says whether the session works at all.
    if not session.verify():
        print("🔒 the session does not work — the bot is waiting for a fresh cookie")
    else:
        # A safe mode left over from the dead session must not keep the
        # bot asleep now that it works again.
        risk.clear_session_safe_mode()

    # The push channel. When Instagram delivers a message over the socket
    # the bot answers it straight away instead of waiting for the poll.
    bridge = None
    if bool(cfg.get("realtime.enabled", True)):
        bridge = RealtimeBridge(api.cl, cfg, on_message=lambda push: bot.handle_realtime(push))

    # The background job runner. Long commands — a scan, a cleanup — run
    # here instead of inside the poll, so the bot keeps answering while
    # they do and their progress comes back live.
    jobs = JobRunner(cfg, store)
    jobs.start()

    router = CommandRouter(
        api,
        cfg,
        store=store,
        guardrails=guardrails,
        session=session,
        risk=risk,
        jobs=jobs,
    )
    bot = DMBot(api, cfg, store, guardrails, command_router=router, risk=risk)

    # The automatic follow from the suggestion list.
    auto = AutoFollower(api, cfg, store, router=router, risk=risk)

    # The jobs answer into the conversation they were started from. The
    # client is read through the bot, so a rebuilt session is picked up
    # without restarting anything.
    def _notify(thread_id: str, text: str) -> None:
        if not thread_id or not text:
            return
        try:
            bot.client.send_text(thread_id, text)
        except Exception as exc:  # noqa: BLE001
            log.warning("could not post a message: %s", exc)

    jobs.notifier = _notify
    auto.notify = lambda text: _notify(self_thread_id(bot), text)

    if args.prime:
        bot.prime()
        print("✅ the conversation was recorded as seen; nothing will be run")

    if bridge is not None:
        bridge.start()
        print("📡 the push channel is connecting — answers will come in seconds")

    poll = int(cfg.get("behaviour.poll_seconds", 5) or 5)

    def _rewire() -> None:
        """Point every part of the bot at the client that is alive now."""
        nonlocal api
        api = session.client()
        api.risk = risk
        bot.client = api
        router.client = api
        auto.client = api
        risk.clear_session_safe_mode()

    # The tasks the HTTP API can queue. They run on the watch loop, so
    # the session is only ever used by one thread.
    def _task_follow(task) -> tuple[bool, str]:
        username = str(task.payload.get("username") or "").lstrip("@")
        if not username:
            return (False, "no username")
        ok = router.client.follow(username)
        if ok:
            router._record("follow", username, detail="api")
        return (ok, f"followed @{username}" if ok else f"could not follow @{username}")

    def _task_unfollow(task) -> tuple[bool, str]:
        username = str(task.payload.get("username") or "").lstrip("@")
        if not username:
            return (False, "no username")
        ok = router.client.unfollow(username)
        if ok:
            router._record("unfollow", username, detail="api")
        return (ok, f"unfollowed @{username}" if ok else f"could not unfollow @{username}")

    def _task_suggestions(task) -> tuple[bool, str]:
        answer = auto.run_once(notify=False)
        return (True, str(answer))

    handlers = {
        "auto:follow": _task_follow,
        "auto:unfollow": _task_unfollow,
        "auto:suggestions": _task_suggestions,
    }

    print(f"🤖 watching as @{session.status().username} (every {poll}s, Ctrl-C to stop)")
    while not stopping["flag"]:
        try:
            if session.alive:
                result = bot.poll_once()
                if result.inbound or result.replied or result.commands:
                    print(f"[{time.strftime('%H:%M:%S')}] {result.summary()}")
                if result.needs_reauth:
                    session.mark_dead("the conversation said the session expired")
        except InstagramError as exc:
            log.error("poll failed: %s", exc)
            if getattr(exc, "needs_reauth", False):
                session.mark_dead(str(exc))
        except Exception as exc:  # noqa: BLE001
            log.exception("poll failed: %s", exc)

        if not session.alive:
            # Instagram revoked the session. Nothing works until a new
            # cookie is in place, so the bot tries to build it again and
            # then waits — instead of asking the same dead question every
            # minute.
            if _rebuild(risk) and session.verify():
                _rewire()
            else:
                print(f"🔒 the session is gone — waiting {int(dead_gap)}s before trying again")
                if args.once:
                    break
                time.sleep(dead_gap)
                continue

        # The tasks the HTTP API queued.
        try:
            scheduler.run_due(handlers)
        except Exception as exc:  # noqa: BLE001
            log.warning("the task queue failed: %s", exc)

        # The automatic follow from the suggestion list.
        try:
            if auto.due():
                answer = auto.run_once()
                if answer:
                    print(f"🤖 automatic follow: {answer}")
        except Exception as exc:  # noqa: BLE001
            log.warning("the automatic follow failed: %s", exc)

        if args.once:
            break

        # Wait for the next tick, but wake immediately if a message arrives
        # over the push channel.
        if bot.wake.wait(timeout=poll):
            bot.wake.clear()

    jobs.stop()
    if keepalive:
        keepalive.stop()
    if bridge is not None:
        bridge.stop()
    if httpd is not None:
        try:
            httpd.shutdown()
        except Exception:  # noqa: BLE001
            pass
    print("👋 stopped")
    api.close()
    return 0


def self_thread_id(bot) -> str:
    """The id of the note-to-self conversation, if it is known."""
    try:
        return bot._remembered_thread_id()
    except Exception:  # noqa: BLE001
        return ""


def cmd_serve(args) -> int:
    from .api import APIContext, serve, token_from_env

    cfg, store, guardrails = _prepare(args)
    session = SessionManager(cfg)
    port = _api_port(cfg, override=args.port)
    token = token_from_env()

    ctx = APIContext(
        cfg=cfg,
        store=store,
        guardrails=guardrails,
        token=token,
        started_at=time.time(),
        session_state=session.health,
        session_install=session.install_cookie,
        log_file=cfg.resolve("logging.file") if cfg.get("logging.file") else None,
    )
    server = serve(ctx, port=port)
    print(f"🌐 the control API is listening on port {port}")
    if not token:
        print("   ⚠️  set IGBOT_API_TOKEN — without it only /api/health is open")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
    return 0


def cmd_selftest(args) -> int:
    """Send a message to yourself so you can see the whole path work."""
    cfg, store, *_ = _prepare(args)
    session, api = _client(cfg)
    threads = api.threads(amount=30)
    target = None
    for t in threads:
        if t.is_self:
            target = t
            break
    if target is None:
        print("❌ no note-to-self conversation was found")
        api.close()
        return 1
    text = f"🤖 InstaBaileys self test — {time.strftime('%Y-%m-%d %H:%M:%S')}"
    sent = api.send_text(target.id, text)
    if sent.ok:
        print(f"✅ sent to your own conversation ({target.id})")
    else:
        print(f"❌ {sent.detail}")
    api.close()
    return 0 if sent.ok else 1


def cmd_stats(args) -> int:
    cfg, store, guardrails = _prepare(args)
    stats = guardrails.stats()
    for key, value in stats.items():
        print(f"{key}: {value}")
    counts = store.connection_counts()
    print(
        f"graph: {counts.get('followers', 0)} followers · "
        f"{counts.get('following', 0)} following"
    )
    print("\nrecent actions:")
    for row in store.recent_actions(limit=10):
        print(f"  {row['kind']} {row['target'] or ''} {row['detail'] or ''}".rstrip())
    return 0


def cmd_protocol(args) -> int:
    """Show or re-check the app identity the bot is wearing."""
    cfg, store, *_ = _prepare(args)
    session = SessionManager(cfg)
    api = session.open()
    protocol = session.protocol

    if args.probe:
        print("probing every known identity…")
        results = protocol.probe(api.cl)
        for r in results:
            mark = "✅" if r["ok"] else "❌"
            print(f"{mark} {r['version']} (app id {r['app_id']}) — {r['detail']} [{r['ms']} ms]")
    else:
        state = protocol.state
        print(f"app id      : {state.identity.app_id}")
        print(f"version     : {state.identity.version} ({state.identity.version_code})")
        print(f"device      : {state.identity.manufacturer} {state.identity.model}")
        print(f"working     : {state.working} — {state.detail}")
        print("\nknown identities:")
        for c in protocol.candidates():
            print(f"  {c['version']:<18} app id {c['app_id']}  {c['label']}")
    api.close()
    return 0


def cmd_realtime(args) -> int:
    """Test the push channel."""
    cfg, store, *_ = _prepare(args)
    session, api = _client(cfg)

    got = []
    bridge = RealtimeBridge(api.cl, cfg, on_message=lambda m: got.append(m))
    print("connecting to the push channel…")
    bridge.start()

    deadline = time.time() + (args.seconds or 60)
    while time.time() < deadline:
        if bridge.connected and not args.expect:
            break
        if got:
            break
        time.sleep(0.5)

    print(json.dumps(bridge.health(), indent=2, default=str))
    if got:
        print(f"\n✅ {len(got)} message(s) arrived over the push channel")
        for m in got[:5]:
            print(f"   thread {m.thread_id}: {m.text[:60]!r}")
    elif bridge.connected:
        print("\n✅ the push channel is connected and subscribed (no message arrived in the window)")
    else:
        print("\n⚠️  the push channel did not connect — the bot will fall back to polling")
    bridge.stop()
    api.close()
    return 0


def cmd_risk(args) -> int:
    """Show the risk dashboard."""
    cfg, store, *_ = _prepare(args)
    risk = RiskGuard(cfg, store)
    for key, value in risk.score().items():
        print(f"{key}: {value}")
    return 0


def cmd_engine(args) -> int:
    """Show which engine is working and how fast it is."""
    cfg, store, *_ = _prepare(args)
    from .bulk import BulkEngine

    engine = BulkEngine(cfg)
    print(f"engine: {engine.engine()}")
    print(f"binary: {engine.binary() or 'not built — Python is doing the work'}")
    probe = engine.probe()
    if probe.get("ok"):
        print(f"ops: {', '.join(probe.get('ops') or [])}")
    else:
        print(f"probe: {probe.get('error')}")
    return 0


# -------------------------------------------------------------------- parser
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="igbot",
        description="InstaBaileys — an Instagram bot that follows and unfollows, and nothing else.",
    )
    p.add_argument("--root", default=os.environ.get("IGBOT_ROOT", "."), help="project folder")
    p.add_argument("--version", action="version", version=f"InstaBaileys {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    login = sub.add_parser("login", help="authenticate and save the session")
    login.add_argument("--sessionid", help="the sessionid cookie value")
    login.add_argument("--cookie-file", help="a cookie header / cookies.txt file")
    login.add_argument("--username", help="your Instagram username")
    login.add_argument("--password", help="your Instagram password")
    login.set_defaults(func=cmd_login)

    doctor = sub.add_parser("doctor", help="check the session, the engine and the graph")
    doctor.set_defaults(func=cmd_doctor)

    follow = sub.add_parser("follow", help="follow an account")
    follow.add_argument("username")
    follow.set_defaults(func=cmd_follow)

    unfollow = sub.add_parser("unfollow", help="unfollow an account")
    unfollow.add_argument("username")
    unfollow.set_defaults(func=cmd_unfollow)

    scan = sub.add_parser("scan", help="read every follower and following")
    scan.set_defaults(func=cmd_scan)

    suggest = sub.add_parser("suggest", help="the accounts Instagram suggests")
    suggest.add_argument("--limit", type=int, default=50)
    suggest.set_defaults(func=cmd_suggest)

    steal = sub.add_parser("steal", help="show another account's followers")
    steal.add_argument("username")
    steal.add_argument("--limit", type=int, default=50)
    steal.set_defaults(func=cmd_steal)

    watch = sub.add_parser("watch", help="the 24/7 loop")
    watch.add_argument("--once", action="store_true", help="one pass and exit")
    watch.add_argument("--prime", action="store_true", help="record the conversation as seen and exit")
    watch.add_argument("--poll", type=int, help="seconds between polls")
    watch.add_argument("--baseline", action="store_true", help="read but never run")
    watch.set_defaults(func=cmd_watch)

    serve = sub.add_parser("serve", help="run the control API")
    serve.add_argument("--port", type=int)
    serve.set_defaults(func=cmd_serve)

    selftest = sub.add_parser("selftest", help="send a test message to yourself")
    selftest.set_defaults(func=cmd_selftest)

    stats = sub.add_parser("stats", help="show the counters")
    stats.set_defaults(func=cmd_stats)

    protocol = sub.add_parser("protocol", help="the app identity the bot is wearing")
    protocol.add_argument("--probe", action="store_true", help="test every known identity")
    protocol.set_defaults(func=cmd_protocol)

    realtime = sub.add_parser("realtime", help="test the push channel")
    realtime.add_argument("--seconds", type=int, help="how long to listen")
    realtime.add_argument("--expect", action="store_true", help="wait for a real message")
    realtime.set_defaults(func=cmd_realtime)

    risk = sub.add_parser("risk", help="the risk dashboard")
    risk.set_defaults(func=cmd_risk)

    engine = sub.add_parser("engine", help="which engine is working and how fast")
    engine.set_defaults(func=cmd_engine)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        print("\ninterrupted")
        return 130
    except LoginError as exc:
        print(f"❌ {exc}")
        return 1
    except InstagramError as exc:
        print(f"❌ {exc}")
        return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
