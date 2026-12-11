"""Autonomous VyralX viral channel driver.

Each cycle it:

1. reads the Shorts tabs of the five creators behind the channel's first four
   uploads, then YouTube's recommendation graph rooted at those exact clips, and
   keeps only clips that already prove view potential in the channel's lanes;
2. auditions each candidate's audio through the subtitles-only production loop;
3. edits eligible source clips into the channel format (1080x1920, impact
   subtitles, category-matched BGM) and records rights/attribution evidence;
4. holds the resulting publish job for approval. The autopilot does not drain
   the publish queue or upload videos.

Each cycle runs inside a total wall-clock budget
(``viral_autopilot_cycle_budget_seconds``, default 5400s, TASK-VYR-001):
no new audition or publish job starts past the deadline, so a cycle
terminates instead of running unbounded past the daemon's 6h interval.
A single in-flight audition or worker job is a blocking call with no
deadline of its own and may still overrun the budget.

    python scripts/run_viral_autopilot.py            # one cycle
    python scripts/run_viral_autopilot.py --loop     # run the channel forever
    python scripts/run_viral_autopilot.py --discover-only
"""
from __future__ import annotations

import argparse
import json
import logging
import socket
import time
from datetime import datetime, timezone
from pathlib import Path

from app.config import Settings, get_settings
from app.database import Base, SessionLocal, engine
from app.migrations import run_additive_migrations
from app.services.viral_discovery import (
    discover_candidates,
    discover_candidates_api,
    used_source_video_ids,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("vyralx.viral_autopilot")

# Auditioning is expensive (download + Whisper), so a candidate that is rejected
# on its merits must not come back on the next cycle. Without this ledger the
# pool is re-ranked identically every run and the same narrated clip is
# re-downloaded forever, starving the channel of uploads.
_REJECT_LEDGER = Path(__file__).resolve().parents[1] / "data" / "rejected_sources.json"
_REJECT_LIMIT = 500

# Failures that say nothing about the clip itself: a retry may succeed once the
# network, the cookie jar or the render host recovers.
_TRANSIENT_REASONS = {
    "audio_unavailable",
    "download_failed",
    "render_failed",
    "tts_failed",
    "upload_failed",
    "timeout",
    # TASK-VYR-014: the vision model being unreachable (or briefly returning
    # unusable replies) is infrastructure, not a verdict on the clip.
    "vision_unavailable",
}


def _load_rejections() -> dict[str, dict]:
    try:
        raw = json.loads(_REJECT_LEDGER.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _rejected_ids() -> set[str]:
    return {str(key) for key in _load_rejections()}


def _record_rejection(video_id: str, reason: str) -> None:
    """Persist a permanent rejection so the pool advances on the next cycle."""
    if not video_id or str(reason).lower() in _TRANSIENT_REASONS:
        return
    data = _load_rejections()
    data[str(video_id)] = {
        "reason": str(reason),
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    if len(data) > _REJECT_LIMIT:
        newest = sorted(data.items(), key=lambda item: item[1].get("at", ""))[-_REJECT_LIMIT:]
        data = dict(newest)
    try:
        _REJECT_LEDGER.parent.mkdir(parents=True, exist_ok=True)
        staging = _REJECT_LEDGER.with_suffix(".json.tmp")
        staging.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        staging.replace(_REJECT_LEDGER)
    except OSError as exc:
        log.warning("Could not persist rejection for %s: %s", video_id, exc)


def bootstrap() -> Settings:
    settings = get_settings()
    settings.prepare_directories()
    Path(settings.render_dir).mkdir(parents=True, exist_ok=True)
    Base.metadata.create_all(bind=engine)
    run_additive_migrations(engine)
    try:
        from app.media_store import bootstrap_media_schema

        bootstrap_media_schema()
    except Exception as exc:  # media warehouse is optional
        log.info("Media warehouse bootstrap skipped: %s", exc)
    return settings


def produce_one(settings: Settings, *, max_candidates: int, deadline: float | None = None) -> dict:
    """Run the owner-compliant subtitles-only production loop.

    The legacy autopilot could synthesize commentary and queue it for upload.
    Scheduled production now uses ``viral_loop``, which requires source speech
    and a transcript, adds subtitles and matched BGM, and holds publish jobs
    for review. No result from this path is treated as upload-ready.
    """
    from app.services.viral_loop import run_viral_loop_cycle

    with SessionLocal() as db:
        result = run_viral_loop_cycle(
            db,
            force=True,
            max_attempts=max_candidates,
            deadline=deadline,
        )
    return {"status": "SUBTITLE_ONLY_LOOP", "result": result}


def drain_publish_queue(timeout_seconds: int = 1800, *, deadline: float | None = None) -> dict:
    """Drain the publish queue, bounded by the smaller of the drain timeout and the cycle deadline.

    TASK-VYR-001: ``deadline`` is a ``time.monotonic()`` value for the
    whole cycle. A single ``run_once()`` job is itself unbounded, so
    the drain can still overrun on one long job — but no new job is
    started once the deadline has passed.
    """
    from app.worker import run_once

    started = time.time()
    if deadline is not None:
        timeout_seconds = max(0.0, min(float(timeout_seconds), deadline - time.monotonic()))
    uploaded = 0
    idle = 0
    while time.time() - started < timeout_seconds:
        if run_once():
            uploaded += 1
            idle = 0
            continue
        idle += 1
        if idle >= 3:
            break
        time.sleep(2)
    return {"jobs_processed": uploaded, "seconds": round(time.time() - started, 1)}


def report(limit: int = 5) -> None:
    from sqlalchemy import select

    from app.models import PublishJob

    with SessionLocal() as db:
        jobs = db.scalars(select(PublishJob).order_by(PublishJob.id.desc()).limit(limit)).all()
        for job in jobs:
            log.info(
                "publish id=%s status=%s privacy=%s video=https://youtu.be/%s error=%s",
                job.id, job.status, job.privacy_status, job.youtube_video_id or "-",
                (job.error or "")[:200],
            )


def _snapshot_ypp(settings: Settings) -> None:
    """TASK-VYR-014: one channel snapshot per cycle for the YPP tracker.

    Tracking is observability, not production: any failure is logged and
    swallowed so a stats outage can never block an upload cycle.
    """
    if not getattr(settings, "ypp_tracker_enabled", True):
        return
    try:
        from app.services.ypp_tracker import snapshot_channel

        with SessionLocal() as db:
            status = snapshot_channel(db, settings)
        snap = status.get("snapshot", {})
        progress = status.get("progress", {})
        log.info(
            "YPP tracker: subs=%s tracked_shorts_views_90d=%s fan_funding_eligible=%s ad_tier_eligible=%s",
            snap.get("subscriber_count"),
            snap.get("shorts_views_90d_tracked"),
            progress.get("fan_funding_tier", {}).get("eligible"),
            progress.get("ad_revenue_tier", {}).get("eligible"),
        )
    except Exception as exc:
        log.info("YPP snapshot skipped: %s", exc)


def run_cycle(settings: Settings, args: argparse.Namespace) -> dict:
    """Run one autopilot cycle inside the total wall-clock budget.

    TASK-VYR-001: the budget (settings
    ``viral_autopilot_cycle_budget_seconds``, default 5400s, or the
    ``--cycle-budget`` override) covers discovery + auditions + the
    publish drain. The deadline is computed once here and handed down,
    so the cycle terminates instead of running unbounded past the
    daemon's 6h interval.
    """
    budget = float(getattr(args, "cycle_budget", 0) or 0)
    if budget <= 0:
        budget = float(getattr(settings, "viral_autopilot_cycle_budget_seconds", 5400))
    started = time.monotonic()
    deadline = started + budget
    _snapshot_ypp(settings)
    produced = produce_one(
        settings,
        max_candidates=args.max_candidates,
        deadline=deadline,
    )
    elapsed = round(time.monotonic() - started, 1)
    produced["seconds"] = elapsed
    produced["budget_seconds"] = budget
    log.info("Production step: %s (%.1fs of %.0fs budget)", produced.get("status"), elapsed, budget)
    if produced.get("status") != "PRODUCED":
        return produced
    log.info("Edit mode: %s", produced["result"].get("edit_mode"))
    log.info("Queued publish job: %s", produced["result"].get("publish_job_id"))
    drained = drain_publish_queue(timeout_seconds=args.timeout, deadline=deadline)
    log.info("Queue drain: %s", drained)
    report()
    produced["seconds"] = round(time.monotonic() - started, 1)
    return produced


def _acquire_single_instance_lock() -> socket.socket | None:
    """Hold a localhost port for the life of the loop so only one runs."""
    lock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        lock.bind(("127.0.0.1", 8765))
        lock.listen(1)
    except OSError:
        lock.close()
        return None
    return lock


def main() -> None:
    parser = argparse.ArgumentParser(description="VyralX autonomous viral channel driver")
    parser.add_argument("--loop", action="store_true", help="run cycles forever")
    parser.add_argument("--interval", type=int, default=0, help="minutes between cycles (default: settings)")
    parser.add_argument("--max-candidates", type=int, default=10, help="candidates to audition per cycle")
    parser.add_argument("--timeout", type=int, default=1800, help="max seconds per publish drain")
    parser.add_argument(
        "--cycle-budget", type=int, default=0,
        help="max wall-clock seconds per cycle (0 = settings default 5400)",
    )
    parser.add_argument("--allow-narrated", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--discover-only", action="store_true", help="print ranked candidates and exit")
    args = parser.parse_args()

    settings = bootstrap()
    log.info(
        "Viral autopilot: channel=%s privacy=%s source-policy=%s",
        settings.channel_name or "(unset)",
        settings.autonomous_publish_privacy,
        getattr(settings, "viral_source_policy", "transformative"),
    )

    if args.discover_only:
        with SessionLocal() as db:
            candidates = discover_candidates(limit=12, exclude_ids=used_source_video_ids(db))
        for candidate in candidates:
            log.info(
                "%.2f | %ss | %s views | %s | %s",
                candidate.score, int(candidate.duration), candidate.view_count,
                candidate.category, candidate.title[:80],
            )
        return

    # Every mode takes the lock: the timer fires a one-shot cycle, and a manual
    # cycle running at the same time would double the render load on a 2-vCPU
    # host and race the same candidate into two publish jobs.
    lock = _acquire_single_instance_lock()
    if lock is None:
        log.error("Another autopilot cycle is already running; exiting.")
        return

    if not args.loop:
        run_cycle(settings, args)
        return

    log.info("Autopilot loop lock acquired (127.0.0.1:8765)")

    interval = max(10, args.interval or settings.autonomous_run_interval_minutes)
    while True:
        try:
            run_cycle(settings, args)
        except Exception:
            log.exception("Cycle failed; continuing")
        log.info("Sleeping %d minutes", interval)
        time.sleep(interval * 60)


if __name__ == "__main__":
    main()
