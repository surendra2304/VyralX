"""TASK-P11-13: QA gate runner parsers + fail-closed assembly.

Hermetic: every subprocess goes through an injected fake runner, so no
network, yt-dlp, or ffmpeg is needed. Pins: --list-subs counting
(158-row auto list, 0/0 absence, uploaded-present), ebur128 parsing,
loudness pass band, watermark marker, and the BLOCKED assembly when
the VYR-056 download fails.
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "qa_gate_runner.py"
_spec = importlib.util.spec_from_file_location("qa_gate_runner", _SCRIPT)
runner_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(runner_mod)


def _subs_text(auto_rows: int, uploaded_rows: int) -> str:
    lines = []
    if auto_rows:
        lines.append("Available automatic captions for abc123:")
        lines.append("Language Name       Formats")
        for i in range(auto_rows):
            lines.append(f"en-{i} English-{i} vtt")
    else:
        lines.append("abc123 has no automatic captions")
    if uploaded_rows:
        lines.append("Available subtitles for abc123:")
        lines.append("Language Name       Formats")
        for i in range(uploaded_rows):
            lines.append(f"hi-{i} Hindi-{i} vtt")
    else:
        lines.append("abc123 has no subtitles")
    return "\n".join(lines)


def test_parse_list_subs_158_auto_zero_uploaded():
    counts = runner_mod.parse_list_subs(_subs_text(158, 0))
    assert counts == {
        "auto_count": 158,
        "uploaded_count": 0,
        "auto_present": True,
        "uploaded_present": False,
    }


def test_parse_list_subs_info_prefixed_header():
    # Live yt-dlp 2026.10.21 prefixes section headers with "[info] "
    # and interleaves extractor progress lines before them.
    text = "\n".join(
        [
            "[youtube] Extracting URL: https://www.youtube.com/watch?v=abc123",
            "[info] Available automatic captions for abc123:",
            "Language Name                  Formats",
            "ab       Abkhazian             vtt, srt, ttml",
            "en       English               vtt, srt, ttml",
            "abc123 has no subtitles",
        ]
    )
    counts = runner_mod.parse_list_subs(text)
    assert counts["auto_count"] == 2
    assert counts["uploaded_count"] == 0


def test_parse_list_subs_none():
    counts = runner_mod.parse_list_subs(_subs_text(0, 0))
    assert counts["auto_count"] == 0
    assert counts["uploaded_count"] == 0
    assert counts["auto_present"] is False


def test_parse_list_subs_uploaded_present():
    counts = runner_mod.parse_list_subs(_subs_text(2, 3))
    assert counts["auto_count"] == 2
    assert counts["uploaded_count"] == 3
    assert counts["uploaded_present"] is True


def test_parse_ebur128():
    text = "Summary:\n  Integrated loudness:\n    I: -14.2 LUFS\n  True peak:\n    Peak: -1.5 dBFS\n"
    metrics = runner_mod.parse_ebur128(text)
    assert metrics["integrated_loudness_lufs"] == -14.2
    assert metrics["true_peak_dbfs"] == -1.5


def _fake_runner_factory(subs: str, download_rc: int, media_name: str | None = None):
    def fake(cmd, timeout):
        joined = " ".join(cmd)
        if "--list-subs" in joined:
            return subprocess.CompletedProcess(cmd, 0, stdout=subs, stderr="")
        if "ejs:github" in joined:
            if media_name:
                out = Path(cmd[cmd.index("-o") + 1].replace("%(ext)s", "mp4"))
                out.write_bytes(b"fake-media")
            return subprocess.CompletedProcess(
                cmd, download_rc, stdout="", stderr="n challenge solving failed"
            )
        if "ebur128" in joined:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="", stderr="I: -14.0 LUFS\nPeak: -2.0 dBFS\n"
            )
        if "ffprobe" in joined:
            payload = {"format": {"tags": {"comment": "vyralx-provenance:rec1"}}}
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
        if "volumedetect" in joined:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="",
                stderr="mean_volume: -20.5 dB\nmax_volume: -3.0 dB\n",
            )
        raise AssertionError(f"unexpected command: {joined}")

    return fake


def test_candidate_blocked_when_download_fails(tmp_path):
    fake = _fake_runner_factory(_subs_text(158, 0), download_rc=1)
    res = runner_mod.run_candidate(
        {"id": "Lq2L3KGVzkY", "title": "t"}, "yt-dlp", None, tmp_path, 30.0, runner=fake
    )
    assert res["gates"]["caption_track"]["status"] == "MEASURED"
    assert res["gates"]["caption_track"]["auto_count"] == 158
    assert res["download"]["rc"] == 1
    for gate in ("bgm", "watermark", "loudness"):
        assert res["gates"][gate]["status"] == "BLOCKED"
        assert res["gates"][gate]["download_rc"] == 1


def test_candidate_measured_when_media_downloads(tmp_path):
    fake = _fake_runner_factory(_subs_text(0, 0), download_rc=0, media_name="x.mp4")
    res = runner_mod.run_candidate(
        {"id": "abc123", "title": "t"}, "yt-dlp", None, tmp_path, 30.0, runner=fake
    )
    assert res["gates"]["caption_track"]["auto_count"] == 0
    assert res["gates"]["loudness"]["status"] == "MEASURED"
    assert res["gates"]["loudness"]["passed"] is True
    assert res["gates"]["loudness"]["integrated_loudness_lufs"] == -14.0
    assert res["gates"]["watermark"]["status"] == "MEASURED"
    assert res["gates"]["watermark"]["passed"] is True
    assert res["gates"]["bgm"]["status"] == "UNMEASURED_NO_ASS"
    assert res["gates"]["bgm"]["mean_volume_db"] == -20.5


def test_caption_gate_failed_on_nonzero_exit():
    def fake(cmd, timeout):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="boom")

    res = runner_mod.caption_gate("abc123", "yt-dlp", None, 30.0, runner=fake)
    assert res["status"] == "FAILED"
    assert res["rc"] == 1


def test_bgm_gate_failed_on_ffmpeg_nonzero_exit():
    def fake(cmd, timeout):
        return subprocess.CompletedProcess(
            cmd, 1, stdout="mean_volume: -20.0 dB\n", stderr="decode error"
        )

    res = runner_mod.bgm_gate("broken.mp4", "ffmpeg", 30.0, runner=fake)
    assert res == {
        "status": "FAILED",
        "reason": "ffmpeg_nonzero_exit",
        "rc": 1,
        "stderr_tail": "decode error",
    }

def test_api_discover_unsplash_hides_provider_error_details(monkeypatch):
    from fastapi.testclient import TestClient
    from app.config import get_settings
    from app.main import app

    client = TestClient(app)
    headers = {"Authorization": f"Bearer {get_settings().api_key}"}

    def fail_search(*args, **kwargs):
        raise RuntimeError("private provider credential detail")

    monkeypatch.setattr("app.services.unsplash.search_photos", fail_search)
    response = client.post(
        "/api/discover/unsplash", json={"query": "ocean"}, headers=headers
    )

    assert response.status_code == 502
    assert response.json()["detail"] == (
        "Unsplash photo search is temporarily unavailable; try again later or check provider configuration."
    )
    assert "private provider credential detail" not in response.text
