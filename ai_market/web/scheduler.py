"""Runs the pipeline on a schedule inside the web process.

A separate cron entry would work equally well, and the README documents that
option. Keeping the scheduler in-process buys three things that matter when the
app is a single container: the run interval is one env var rather than a
platform-specific cron syntax, ``/healthz`` can report when the last run
happened and whether it worked, and ``POST /api/run`` can ask for a run now
without a second entry point.

Exactly one run happens at a time. A run that raises is recorded and the loop
continues - a scheduler that dies on the first bad night is worse than no
scheduler at all.
"""

from __future__ import annotations

import logging
import random
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Optional

from .. import db, pipeline
from ..agents.impact_analyzer import AnalyzerConfigError
from ..config import Settings, get_settings

logger = logging.getLogger(__name__)

#: Grace period before the first scheduled run, so the service reports ready
#: before it starts doing work.
STARTUP_DELAY_SECONDS = 5.0


class PipelineScheduler:
    def __init__(
        self,
        settings: Optional[Settings] = None,
        runner: Optional[Callable[[], Any]] = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._runner = runner or self._default_run
        self._thread: Optional[threading.Thread] = None
        self._wake = threading.Event()
        self._stopping = threading.Event()
        self._lock = threading.Lock()
        self._state: Dict[str, Any] = {
            "runs": 0,
            "failures": 0,
            "last_run_at": None,
            "last_status": "never_run",
            "last_error": None,
            "last_report": {},
            "next_run_at": None,
            "in_progress": False,
        }

    # -- lifecycle -------------------------------------------------------

    @property
    def enabled(self) -> bool:
        return self.settings.run_interval_seconds > 0

    def start(self) -> None:
        """Start the loop. Runs even when the interval is 0, to serve manual triggers."""
        if self._thread is not None:
            return
        self._stopping.clear()
        self._thread = threading.Thread(target=self._loop, name="pipeline-scheduler", daemon=True)
        self._thread.start()
        logger.info(
            "scheduler started (%s)",
            f"{self.settings.run_interval_seconds}s" if self.enabled else "manual only",
        )

    def stop(self, timeout: float = 10.0) -> None:
        self._stopping.set()
        self._wake.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=timeout)
        logger.info("scheduler stopped")

    def trigger(self) -> bool:
        """Ask for a run as soon as the loop is free. False if one is already going."""
        if self._state["in_progress"]:
            return False
        self._wake.set()
        return True

    # -- the loop --------------------------------------------------------

    def _delay(self, first: bool) -> Optional[float]:
        """Seconds until the next scheduled run, or None to wait for a trigger."""
        if not self.enabled:
            self._state["next_run_at"] = None
            return None
        if first:
            delay = min(STARTUP_DELAY_SECONDS, float(self.settings.run_interval_seconds))
        else:
            # Jitter keeps several replicas from hitting the same feeds together.
            interval = float(self.settings.run_interval_seconds)
            delay = interval + random.uniform(0, interval * 0.1)
        self._state["next_run_at"] = (
            datetime.now(timezone.utc) + timedelta(seconds=delay)
        ).isoformat(timespec="seconds")
        return delay

    def _loop(self) -> None:
        first = True
        while not self._stopping.is_set():
            triggered = self._wake.wait(self._delay(first))
            self._wake.clear()
            first = False
            if self._stopping.is_set():
                break
            self.run_once(trigger="manual" if triggered else "schedule")

    # -- one run ---------------------------------------------------------

    def _default_run(self) -> Any:
        with db.session(self.settings.db_path) as conn:
            return pipeline.run(conn, settings=self.settings)

    def run_once(self, trigger: str = "manual") -> Dict[str, Any]:
        """Run the pipeline once, recording the outcome. Never raises."""
        if not self._lock.acquire(blocking=False):
            logger.info("run already in progress; skipping this %s trigger", trigger)
            return self.status()
        self._state["in_progress"] = True
        try:
            report = self._runner()
            self._state["last_report"] = (
                report.as_dict() if hasattr(report, "as_dict") else {}
            )
            self._state["last_status"] = "ok"
            self._state["last_error"] = None
            logger.info("scheduled run (%s) complete: %s", trigger, self._state["last_report"])
        except AnalyzerConfigError as exc:
            # Credentials are wrong or missing: every future run fails the same
            # way, so say so loudly rather than logging an identical error hourly.
            self._state["last_status"] = "misconfigured"
            self._state["last_error"] = str(exc)
            self._state["failures"] += 1
            logger.error("scheduled run aborted - analyzer misconfigured: %s", exc)
        except Exception as exc:  # the loop must survive anything a run throws
            self._state["last_status"] = "error"
            self._state["last_error"] = str(exc)
            self._state["failures"] += 1
            logger.exception("scheduled run failed: %s", exc)
        finally:
            self._state["runs"] += 1
            self._state["last_run_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            self._state["in_progress"] = False
            self._lock.release()
        return self.status()

    def status(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "interval_seconds": self.settings.run_interval_seconds,
            "alive": bool(self._thread and self._thread.is_alive()),
            **self._state,
        }
