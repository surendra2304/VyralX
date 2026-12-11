"""Autopilot budget and subtitle-only routing regressions."""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.config import Settings
from app.database import Base
from VyralX.scripts import run_viral_autopilot as autopilot


@pytest.fixture()
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


class _SessionContext:
    def __enter__(self):
        return object()

    def __exit__(self, *_args):
        return False


def test_produce_one_delegates_with_attempt_limit_and_deadline(monkeypatch):
    from app.services import viral_loop

    seen = {}
    monkeypatch.setattr(autopilot, "SessionLocal", _SessionContext)

    def run_cycle(db, **kwargs):
        seen.update(kwargs)
        return {"status": "COMPLETED", "attempts": 0}

    monkeypatch.setattr(viral_loop, "run_viral_loop_cycle", run_cycle)
    result = autopilot.produce_one(Settings(), max_candidates=3, deadline=123.0)

    assert seen == {
        "force": True,
        "max_attempts": 3,
        "deadline": 123.0,
    }
    assert result == {
        "status": "SUBTITLE_ONLY_LOOP",
        "result": {"status": "COMPLETED", "attempts": 0},
    }


def test_drain_capped_by_remaining_budget(tmp_path, db, monkeypatch):
    import app.worker as worker

    clock = {"now": 0.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(time, "sleep", lambda s: None)
    worked = []
    monkeypatch.setattr(worker, "run_once", lambda: worked.append(1) or False)
    # Deadline already passed: the drain must not start a job at all.
    result = autopilot.drain_publish_queue(timeout_seconds=1800, deadline=-1.0)
    assert result["jobs_processed"] == 0
    assert worked == []
    assert result["seconds"] < 1.0
    # 0.05s of budget left: the drain still runs, but it stops on the
    # remaining budget, not on its 1800s timeout.
    result = autopilot.drain_publish_queue(timeout_seconds=1800, deadline=0.05)
    assert result["jobs_processed"] == 0
    assert result["seconds"] < 1.0
    # With the full budget left the drain still runs until the queue
    # stays idle (run_once False three times, sleeps stubbed out).
    worked.clear()
    result = autopilot.drain_publish_queue(timeout_seconds=1800, deadline=60.0)
    assert result["jobs_processed"] == 0
    assert len(worked) == 3


def test_run_cycle_never_drains_upload_queue_for_subtitle_only_loop(monkeypatch):
    settings = Settings(viral_autopilot_cycle_budget_seconds=60, ypp_tracker_enabled=False)
    drains: list[dict] = []
    monkeypatch.setattr(autopilot, "_snapshot_ypp", lambda settings: None)
    monkeypatch.setattr(
        autopilot,
        "produce_one",
        lambda settings, *, max_candidates, deadline: {
            "status": "SUBTITLE_ONLY_LOOP", "result": {"status": "COMPLETED"},
        },
    )
    monkeypatch.setattr(
        autopilot, "drain_publish_queue",
        lambda **kw: drains.append(kw) or {"jobs_processed": 1},
    )
    args = SimpleNamespace(max_candidates=3, timeout=1800, cycle_budget=0)
    result = autopilot.run_cycle(settings, args)

    assert result["status"] == "SUBTITLE_ONLY_LOOP"
    assert result["budget_seconds"] == 60
    assert drains == []
