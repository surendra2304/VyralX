"""Public VyralX excerpts must pass all measured machine-QA gates."""

import pytest

from app import worker


def test_public_subtitle_only_excerpt_requires_all_held_render_gates(monkeypatch, tmp_path):
    render = tmp_path / "framed.mp4"
    render.write_bytes(b"fixture")
    seen = {}

    monkeypatch.setattr(
        worker, "probe_media",
        lambda path: {"duration_seconds": 24.0, "audio_stream_count": 1},
    )

    def qa(path, **kwargs):
        seen["path"] = path
        seen.update(kwargs)
        return {
            "passed": True,
            "failed_gates": [],
            "gates": {
                name: {"passed": True}
                for name in ("caption_track", "bgm", "watermark", "loudness")
            },
        }

    monkeypatch.setattr("app.services.held_render_qa.run_held_render_qa", qa)
    result = worker._public_framed_render_qa(
        render,
        {
            "edit_mode": "subtitle_only",
            "source_video_id": "source-123",
            "bgm_real_track": True,
            "bgm_category": "SPORTS",
            "series": "SPORTS",
        },
        "public",
    )

    assert result["passed"] is True
    assert all(result["gates"][name]["passed"] for name in (
        "caption_track", "bgm", "watermark", "loudness",
    ))
    assert seen["path"] == render
    assert seen["duration"] == 24.0
    assert seen["audio_stream_count"] == 1


def test_public_excerpt_rejects_pass_report_missing_gate_evidence(monkeypatch, tmp_path):
    render = tmp_path / "framed.mp4"
    render.write_bytes(b"fixture")
    monkeypatch.setattr(
        worker, "probe_media",
        lambda path: {"duration_seconds": 24.0, "audio_stream_count": 1},
    )
    monkeypatch.setattr(
        "app.services.held_render_qa.run_held_render_qa",
        lambda *args, **kwargs: {"passed": True, "failed_gates": []},
    )

    with pytest.raises(ValueError, match="incomplete gate evidence"):
        worker._public_framed_render_qa(
            render,
            {
                "edit_mode": "subtitle_only",
                "source_video_id": "source-123",
                "bgm_real_track": True,
            "bgm_category": "SPORTS",
            "series": "SPORTS",
            },
            "public",
        )


@pytest.mark.parametrize("bgm_real_track", [False, None])
def test_public_subtitle_only_excerpt_requires_matched_library_bgm(
    monkeypatch, bgm_real_track
):
    monkeypatch.setattr(
        worker,
        "probe_media",
        lambda path: pytest.fail("BGM policy must fail before media probing"),
    )
    render_options = {
        "edit_mode": "subtitle_only",
        "source_video_id": "source-123",
    }
    if bgm_real_track is not None:
        render_options["bgm_real_track"] = bgm_real_track

    with pytest.raises(ValueError, match="category-matched library music track"):
        worker._public_framed_render_qa("render.mp4", render_options, "public")


def test_public_excerpt_rejects_bgm_tagged_for_another_category(monkeypatch):
    monkeypatch.setattr(
        worker,
        "probe_media",
        lambda path: pytest.fail("category mismatch must fail before media probing"),
    )
    with pytest.raises(ValueError, match="category-matched library music track"):
        worker._public_framed_render_qa(
            "render.mp4",
            {
                "edit_mode": "subtitle_only",
                "source_video_id": "source-123",
                "bgm_real_track": True,
                "bgm_category": "GAMING",
                "series": "SPORTS",
            },
            "public",
        )


@pytest.mark.parametrize(
    "voiceover_fields",
    [
        {"use_voiceover": True},
        {"voiceover_path": "/tmp/narration.wav"},
        {"narration": "A generated voiceover."},
    ],
)
def test_public_subtitle_only_excerpt_rejects_voiceover_metadata(
    monkeypatch, voiceover_fields
):
    monkeypatch.setattr(
        worker,
        "probe_media",
        lambda path: pytest.fail("voiceover metadata must fail before media probing"),
    )

    with pytest.raises(ValueError, match="must not include voiceover or narration"):
        worker._public_framed_render_qa(
            "render.mp4",
            {
                "edit_mode": "subtitle_only",
                "source_video_id": "source-123",
                "bgm_real_track": True,
            "bgm_category": "SPORTS",
            "series": "SPORTS",
                **voiceover_fields,
            },
            "public",
        )


def test_public_subtitle_only_excerpt_fails_closed_when_a_gate_fails(monkeypatch, tmp_path):
    render = tmp_path / "framed.mp4"
    render.write_bytes(b"fixture")
    monkeypatch.setattr(
        worker, "probe_media",
        lambda path: {"duration_seconds": 24.0, "audio_stream_count": 1},
    )
    monkeypatch.setattr(
        "app.services.held_render_qa.run_held_render_qa",
        lambda *args, **kwargs: {
            "passed": False,
            "failed_gates": ["bgm", "watermark"],
        },
    )

    with pytest.raises(ValueError, match="bgm, watermark"):
        worker._public_framed_render_qa(
            render,
            {
                "edit_mode": "subtitle_only",
                "source_video_id": "source-123",
                "bgm_real_track": True,
            "bgm_category": "SPORTS",
            "series": "SPORTS",
            },
            "public",
        )


@pytest.mark.parametrize("edit_mode", ["framed", "commentary", "", "unknown"])
def test_public_legacy_source_excerpt_is_rejected_before_qa(monkeypatch, edit_mode):
    monkeypatch.setattr(
        worker, "probe_media",
        lambda path: pytest.fail("legacy voiceover excerpts must be rejected before QA"),
    )

    with pytest.raises(ValueError, match="subtitle-only"):
        worker._public_framed_render_qa(
            "render.mp4",
            {
                "edit_mode": edit_mode,
                "source_video_id": "source-123",
                "bgm_real_track": True,
            "bgm_category": "SPORTS",
            "series": "SPORTS",
            },
            "public",
        )


def test_nonpublic_or_nonexcerpt_render_skips_public_excerpt_gate(monkeypatch, tmp_path):
    monkeypatch.setattr(
        worker, "probe_media",
        lambda path: pytest.fail("non-public and non-framed jobs must not probe here"),
    )

    assert worker._public_framed_render_qa("render.mp4", {"edit_mode": "framed"}, "unlisted") is None
    assert worker._public_framed_render_qa("render.mp4", {"edit_mode": "montage"}, "public") is None


def test_render_audio_policy_rejects_narration_for_every_lane():
    # The worker invokes this policy before any render, regardless of lane.
    with pytest.raises(ValueError, match="must not include voiceover or narration"):
        worker._enforce_source_excerpt_audio_policy({
            "use_voiceover": True,
        })
    with pytest.raises(ValueError, match="must not include voiceover or narration"):
        worker._enforce_source_excerpt_audio_policy({"narration_path": "/tmp/legacy.wav"})


def test_render_audio_policy_allows_music_only_metadata():
    worker._enforce_source_excerpt_audio_policy({
        "edit_mode": "subtitle_only",
        "source_video_id": "source-123",
        "bgm_real_track": True,
            "bgm_category": "SPORTS",
            "series": "SPORTS",
    })
