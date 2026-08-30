"""The in-process scheduler: one run at a time, and it survives bad runs."""

from __future__ import annotations

import threading

import pytest

from ai_market.agents.impact_analyzer import AnalyzerConfigError
from ai_market.config import Settings
from ai_market.pipeline import RunReport
from ai_market.web.scheduler import PipelineScheduler


def scheduler(runner=None, **settings) -> PipelineScheduler:
    base = dict(run_interval_seconds=0, db_path=":memory:")
    base.update(settings)
    return PipelineScheduler(Settings(**base), runner=runner or (lambda: RunReport()))


def test_a_fresh_scheduler_has_not_run():
    status = scheduler().status()
    assert status["last_status"] == "never_run"
    assert status["runs"] == 0
    assert status["alive"] is False


def test_a_successful_run_records_the_report():
    report = RunReport(ingested=3, analyzed=2)
    sched = scheduler(runner=lambda: report)

    status = sched.run_once()

    assert status["last_status"] == "ok"
    assert status["last_error"] is None
    assert status["runs"] == 1
    assert status["last_report"]["ingested"] == 3
    assert status["last_run_at"]


def test_a_failing_run_is_recorded_rather_than_raised():
    def explode():
        raise RuntimeError("feed host melted")

    status = scheduler(runner=explode).run_once()

    assert status["last_status"] == "error"
    assert "melted" in status["last_error"]
    assert status["failures"] == 1


def test_the_loop_keeps_going_after_a_failure():
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("transient")
        return RunReport(analyzed=1)

    sched = scheduler(runner=flaky)
    sched.run_once()
    status = sched.run_once()

    assert status["last_status"] == "ok"
    assert status["runs"] == 2 and status["failures"] == 1


def test_a_misconfigured_analyzer_is_reported_distinctly():
    """Bad credentials are not a transient failure - they need a human."""

    def misconfigured():
        raise AnalyzerConfigError("no credentials")

    status = scheduler(runner=misconfigured).run_once()

    assert status["last_status"] == "misconfigured"
    assert "credentials" in status["last_error"]


def test_only_one_run_happens_at_a_time():
    started = threading.Event()
    release = threading.Event()
    runs = []

    def slow():
        runs.append(1)
        started.set()
        release.wait(timeout=5)
        return RunReport()

    sched = scheduler(runner=slow)
    thread = threading.Thread(target=sched.run_once, daemon=True)
    thread.start()
    assert started.wait(timeout=5)

    sched.run_once()  # a second run while the first is still going
    release.set()
    thread.join(timeout=5)

    assert len(runs) == 1


def test_trigger_is_refused_while_a_run_is_in_progress():
    started = threading.Event()
    release = threading.Event()

    def slow():
        started.set()
        release.wait(timeout=5)
        return RunReport()

    sched = scheduler(runner=slow)
    thread = threading.Thread(target=sched.run_once, daemon=True)
    thread.start()
    assert started.wait(timeout=5)

    assert sched.trigger() is False
    release.set()
    thread.join(timeout=5)
    assert sched.trigger() is True


def test_a_zero_interval_disables_scheduled_runs_but_not_manual_ones():
    sched = scheduler(run_interval_seconds=0)
    assert sched.enabled is False
    assert sched.status()["next_run_at"] is None
    assert sched.run_once()["last_status"] == "ok"


def test_a_started_thread_serves_triggers_and_stops_cleanly():
    ran = threading.Event()
    sched = scheduler(runner=lambda: ran.set() or RunReport())

    sched.start()
    try:
        assert sched.status()["alive"] is True
        assert sched.trigger() is True
        assert ran.wait(timeout=5)
    finally:
        sched.stop(timeout=5)

    assert sched.status()["alive"] is False


def test_an_enabled_scheduler_runs_on_its_own(monkeypatch):
    monkeypatch.setattr("ai_market.web.scheduler.STARTUP_DELAY_SECONDS", 0.05)
    ran = threading.Event()
    sched = scheduler(runner=lambda: ran.set() or RunReport(), run_interval_seconds=60)

    sched.start()
    try:
        # The first scheduled run fires after the short startup delay, not the
        # full interval, so a fresh deploy does not sit idle for 15 minutes.
        assert ran.wait(timeout=15)
    finally:
        sched.stop(timeout=5)

    assert sched.status()["last_status"] == "ok"


def test_starting_twice_does_not_start_a_second_thread():
    sched = scheduler()
    sched.start()
    first = sched._thread
    try:
        sched.start()
        assert sched._thread is first
    finally:
        sched.stop(timeout=5)


def test_stopping_a_scheduler_that_never_started_is_harmless():
    scheduler().stop(timeout=1)
