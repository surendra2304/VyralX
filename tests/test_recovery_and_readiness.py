"""Tests for recover_interrupted_jobs across all durable queues, and the /ready health endpoint."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.database import SessionLocal
from app.main import app
from app.models import AgentTask, PublishJob, RenderJob, VideoProject
from app import worker
from app.worker import recover_interrupted_jobs, run_once

client = TestClient(app)


def test_ready_endpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("app.main.shutil.which", lambda bin: "/usr/bin/ffmpeg")

    # 1. worker_required=False -> ready 200
    monkeypatch.setattr(
        "app.main.settings",
        SimpleNamespace(
            worker_required=False,
            ffmpeg_bin="ffmpeg",
            data_dir=tmp_path,
        ),
    )
    res = client.get("/ready")
    assert res.status_code == 200
    assert res.json()["status"] == "ready"
    assert res.json()["worker"] == "not_required"

    # 2. worker_required=True with missing heartbeat -> degraded 503
    monkeypatch.setattr(
        "app.main.settings",
        SimpleNamespace(
            worker_required=True,
            ffmpeg_bin="ffmpeg",
            data_dir=tmp_path,
            worker_heartbeat_timeout_seconds=30,
        ),
    )
    res_degraded = client.get("/ready")
    assert res_degraded.status_code == 503
    assert res_degraded.json()["worker"] == "missing"

    # 3. worker_required=True with fresh heartbeat -> ready 200
    heartbeat_path = tmp_path / "worker-heartbeat.json"
    heartbeat_path.write_text(
        json.dumps({
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "state": "idle",
        }),
        encoding="utf-8",
    )
    res_healthy = client.get("/ready")
    assert res_healthy.status_code == 200
    assert res_healthy.json()["worker"] == "healthy"


def test_recover_interrupted_jobs_all_queues():
    with SessionLocal() as db:
        # 1. Running render job
        render = RenderJob(
            asset_id=1,
            preset="shorts",
            status="running",
            output_path="",
            options_json="{}",
        )
        # 2. Running agent task
        task = AgentTask(
            task_id="recov-task-" + uuid4().hex[:10],
            task_type="discover.pexels",
            status="running",
            action="discover.pexels",
        )
        # 3. Running video project
        proj = VideoProject(
            project_key="recov-proj-" + uuid4().hex[:10],
            topic="Recover topic",
            video_format="shorts",
            status="running",
        )
        # 4. Uploading publish job without checkpoint -> uncertain
        pub = PublishJob(
            asset_id=1,
            render_job_id=1,
            title="Uploading Publish",
            status="uploading",
            attempts=1,
        )
        db.add_all([render, task, proj, pub])
        db.commit()
        render_id = render.id
        task_id = task.id
        proj_id = proj.id
        pub_id = pub.id

    try:
        counts = recover_interrupted_jobs()
        assert counts["renders"] >= 1
        assert counts["agent_tasks"] >= 1
        assert counts["projects"] >= 1
        assert counts["uploads_uncertain"] >= 1

        with SessionLocal() as db:
            ref_render = db.get(RenderJob, render_id)
            assert ref_render.status == "failed"
            assert "Worker restarted during render" in ref_render.error

            ref_task = db.get(AgentTask, task_id)
            assert ref_task.status == "failed"
            assert "Worker restarted during task execution" in ref_task.error

            ref_proj = db.get(VideoProject, proj_id)
            assert ref_proj.status == "failed"
            assert "Worker restarted while creating this project" in ref_proj.error

            ref_pub = db.get(PublishJob, pub_id)
            assert ref_pub.status == "uncertain"
            assert "Check YouTube Studio/API state" in ref_pub.error
    finally:
        with SessionLocal() as db:
            r = db.get(RenderJob, render_id)
            t = db.get(AgentTask, task_id)
            p = db.get(VideoProject, proj_id)
            pub_item = db.get(PublishJob, pub_id)
            if r:
                db.delete(r)
            if t:
                db.delete(t)
            if p:
                db.delete(p)
            if pub_item:
                db.delete(pub_item)
            db.commit()


def test_agent_task_deadline_and_retry(monkeypatch: pytest.MonkeyPatch):
    from app.worker import process_agent_task

    # 1. Expired deadline
    with SessionLocal() as db:
        expired_task = AgentTask(
            task_id="expired-" + uuid4().hex[:10],
            task_type="discover.pexels",
            status="queued",
            action="discover.pexels",
            deadline="2020-01-01T00:00:00Z",
            attempts=0,
        )
        db.add(expired_task)
        db.commit()
        task_id = expired_task.id

    try:
        process_agent_task(task_id)
        with SessionLocal() as db:
            refreshed = db.get(AgentTask, task_id)
            # Expired deadline raises TimeoutError; since attempts=0 < worker_max_attempts, status set to queued
            assert "Task deadline expired" in refreshed.error
    finally:
        with SessionLocal() as db:
            item = db.get(AgentTask, task_id)
            if item:
                db.delete(item)
                db.commit()


def test_terminal_friday_agent_task_reports_completion(monkeypatch: pytest.MonkeyPatch):
    task_id = "friday-callback-" + uuid4().hex[:10]
    reported: list[dict] = []
    monkeypatch.setattr(
        worker,
        "dispatch_agent_task",
        lambda task_type, payload, db: {"status": "completed", "answer": "ready"},
    )
    monkeypatch.setattr(
        worker,
        "post_friday_task_completion",
        lambda **kwargs: reported.append(kwargs) or {"status": "completed"},
    )
    with SessionLocal() as db:
        task = AgentTask(
            task_id=task_id,
            correlation_id=task_id,
            source_agent="friday",
            task_type="content.generate",
            input_json="{}",
            status="running",
            attempts=1,
        )
        db.add(task)
        db.commit()
        row_id = task.id

    try:
        worker.process_agent_task(row_id)
        assert reported == [{
            "task_id": task_id,
            "status": "completed",
            "result": '{"status": "completed", "answer": "ready"}',
            "error": "",
        }]
    finally:
        with SessionLocal() as db:
            task = db.query(AgentTask).filter(AgentTask.id == row_id).one_or_none()
            if task:
                db.delete(task)
                db.commit()


def test_friday_completion_client_uses_vyralx_key_and_json(monkeypatch: pytest.MonkeyPatch):
    from app.services import peers

    settings_obj = SimpleNamespace(
        friday_url="http://friday:10000",
        friday_api_key="friday-owner-key",
        vyralx_api_key="vyralx-peer-key",
        api_key="operator-key",
    )
    monkeypatch.setattr(peers, "get_settings", lambda: settings_obj)
    captured = {}

    class Response:
        content = b'{"status":"completed"}'

        @staticmethod
        def raise_for_status():
            return None

        @staticmethod
        def json():
            return {"status": "completed"}

    def fake_post(url, **kwargs):
        captured["url"] = url
        captured.update(kwargs)
        return Response()

    monkeypatch.setattr(peers.httpx, "post", fake_post)
    result = peers.post_friday_task_completion(
        task_id="task-vyralx-1",
        status="completed",
        result='{"answer":"done"}',
    )

    assert result == {"status": "completed"}
    assert captured["url"] == "http://friday:10000/api/v1/dispatch/completions"
    assert captured["headers"]["X-Agent-Name"] == "VyralX"
    assert captured["headers"]["X-API-Key"] == "vyralx-peer-key"
    assert captured["params"] == {
        "task_id": "task-vyralx-1",
        "status": "completed",
        "result": '{"answer":"done"}',
        "error": "",
    }
    assert captured["json"]["task_id"] == "task-vyralx-1"


def test_run_once_cycles_through_queues(monkeypatch: pytest.MonkeyPatch):
    """Test run_once rotating across render, project, and publish queue handlers."""
    # 1. Empty queues -> returns False
    with SessionLocal() as db:
        db.query(AgentTask).filter(AgentTask.status == "queued").delete()
        db.query(VideoProject).filter(VideoProject.status == "queued").delete()
        db.query(RenderJob).filter(RenderJob.status == "queued").delete()
        db.query(PublishJob).filter(PublishJob.status == "queued").delete()
        db.commit()

    assert run_once() is False

    # 2. Add queued render job
    with SessionLocal() as db:
        r = RenderJob(
            asset_id=1,
            preset="shorts",
            status="queued",
            output_path="",
            options_json="{}",
        )
        db.add(r)
        db.commit()
        r_id = r.id

    called = []
    monkeypatch.setattr("app.worker.process_render_job", lambda jid: called.append(jid))

    try:
        # Run until the render queue is hit
        found = False
        for _ in range(4):
            if run_once():
                found = True
                break
        assert found is True
        assert r_id in called
    finally:
        with SessionLocal() as db:
            item = db.get(RenderJob, r_id)
            if item:
                db.delete(item)
                db.commit()
