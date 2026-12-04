"""The background job runner.

A long command must not block the bot: the answer comes straight away,
the work happens beside the inbox, the progress comes back into the
chat, and the job can be stopped.
"""

from __future__ import annotations

import time

from ibot.client.base import Thread
from ibot.commands import CommandRouter
from ibot.jobs import JobRunner

THREAD = Thread(id="t9", title="me", usernames=["me"], user_ids=["1"], is_self=True)


def _runner(cfg, store, workers=3):
    runner = JobRunner(cfg, store, max_parallel=workers)
    runner.start()
    return runner


def _wait(job, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if job.status in ("done", "failed", "cancelled"):
            break
        time.sleep(0.01)
    return job


def test_a_long_command_answers_at_once_and_finishes_afterwards(client, cfg, store):
    runner = _runner(cfg, store)
    posted: list[str] = []
    runner.notifier = lambda thread_id, text: posted.append(text)

    router = CommandRouter(client, cfg, store=store, jobs=runner)

    @router.register_long("slowpoke", "a command that takes a moment")
    def _slow(args, thread, progress=None):
        time.sleep(0.15)
        return "the slow work is done"

    answer = router.run("/slowpoke", THREAD)
    # The answer comes straight away — that is the whole point.
    assert "job #" in answer
    assert "background" in answer

    job = _wait(runner.get(1))
    assert job.status == "done"
    assert job.result == "the slow work is done"
    # ... and the result is posted into the chat it was started from.
    deadline = time.time() + 2
    while time.time() < deadline and not posted:
        time.sleep(0.01)
    assert any("the slow work is done" in text for text in posted)
    runner.stop()


def test_two_long_commands_run_side_by_side(client, cfg, store):
    runner = _runner(cfg, store, workers=3)
    router = CommandRouter(client, cfg, store=store, jobs=runner)

    @router.register_long("sleeper", "a command that waits")
    def _sleep(args, thread, progress=None):
        time.sleep(0.4)
        return "awake"

    started = time.time()
    router.run("/sleeper", THREAD)
    router.run("/sleeper", THREAD)
    jobs = [runner.get(1), runner.get(2)]
    for job in jobs:
        _wait(job)
    elapsed = time.time() - started

    assert all(job.status == "done" for job in jobs)
    # Two half-second jobs in parallel take about half a second, not a
    # full one.
    assert elapsed < 0.8
    runner.stop()


def test_a_short_command_answers_while_a_long_one_is_running(client, cfg, store):
    runner = _runner(cfg, store)
    router = CommandRouter(client, cfg, store=store, jobs=runner)

    @router.register_long("sleeper", "a command that waits")
    def _sleep(args, thread, progress=None):
        time.sleep(0.6)
        return "awake"

    router.run("/sleeper", THREAD)
    # The inbox keeps working while the long job is busy.
    answer = router.run("/help", THREAD)
    assert "Command Center" in answer
    runner.stop()


def test_a_job_reports_its_progress(client, cfg, store):
    runner = _runner(cfg, store)
    posted: list[str] = []
    runner.notifier = lambda thread_id, text: posted.append(text)
    router = CommandRouter(client, cfg, store=store, jobs=runner)

    @router.register_long("talker", "a command that talks")
    def _talk(args, thread, progress=None):
        for step in range(4):
            if progress is not None:
                progress(f"step {step}")
                time.sleep(0.01)
        return "finished"

    router.run("/talker", THREAD)
    _wait(runner.get(1))
    assert any("step" in text for text in posted)
    runner.stop()


def test_a_job_can_be_cancelled(client, cfg, store):
    runner = _runner(cfg, store)
    router = CommandRouter(client, cfg, store=store, jobs=runner)
    started = time.time()

    @router.register_long("endless", "a command that never ends")
    def _endless(args, thread, progress=None):
        for _ in range(200):
            if progress is not None:
                progress.check()
            time.sleep(0.02)
        return "never reached"

    router.run("/endless", THREAD)
    time.sleep(0.1)
    assert runner.cancel(1)
    _wait(runner.get(1))
    assert runner.get(1).status == "cancelled"
    assert time.time() - started < 5
    runner.stop()


def test_a_failing_job_does_not_take_the_bot_down(client, cfg, store):
    runner = _runner(cfg, store)
    posted: list[str] = []
    runner.notifier = lambda thread_id, text: posted.append(text)
    router = CommandRouter(client, cfg, store=store, jobs=runner)

    @router.register_long("breaker", "a command that breaks")
    def _break(args, thread, progress=None):
        raise RuntimeError("it broke")

    router.run("/breaker", THREAD)
    _wait(runner.get(1))
    assert runner.get(1).status == "failed"
    assert "it broke" in runner.get(1).error
    # The bot is still there afterwards.
    assert "Command Center" in router.run("/help", THREAD)
    runner.stop()


def test_without_a_runner_the_long_command_just_runs(client, cfg, store):
    router = CommandRouter(client, cfg, store=store)

    @router.register_long("inline", "a command that runs in place")
    def _inline(args, thread, progress=None):
        return "ran in place"

    assert "ran in place" in router.run("/inline", THREAD)


def test_a_job_is_remembered_in_the_database(client, cfg, store):
    runner = _runner(cfg, store)
    router = CommandRouter(client, cfg, store=store, jobs=runner)

    @router.register_long("quick", "a command that takes a moment")
    def _quick(args, thread, progress=None):
        return "done"

    router.run("/quick", THREAD)
    _wait(runner.get(1))
    rows = store.list_jobs()
    assert rows
    assert rows[0]["kind"] == "quick"
    assert rows[0]["status"] == "done"
    runner.stop()
