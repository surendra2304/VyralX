"""TASK-P11-13: machine QA-gate automation over VyralX pool candidates.

Runs the four machine QA gates named for the supervised cycle —
caption-track count, BGM presence, watermark, loudness — over each
candidate in a pool JSON (TASK-P11-16-POOL.json shape) and emits a
per-candidate results JSON. This is the automation leg: prior cycles
(P11-16, P12-06) measured the caption gate by hand and recorded the
media gates BLOCKED on the TASK-VYR-056 download failure; this runner
performs the same measurements mechanically so a cycle needs no manual
per-candidate probing.

Behaviour pinned here (fail-closed, same honesty rules as
app/services/held_render_qa.py):

* caption-track count: ``yt-dlp --list-subs`` per candidate; the
  automatic-caption and uploaded-subtitle language rows are counted
  from the section bodies. A non-zero exit is FAILED, never a count.
* media download uses the TASK-VYR-056 proof command verbatim
  (cookies + ``--remote-components ejs:github``,
  ``-f 'bv*[height<=1080]+ba/b[height<=1080]' --merge-output-format
  mp4``). While VYR-056 stands (deno/EJS n-challenge crash), the
  download fails rc 1 and BGM/watermark/loudness report BLOCKED with
  the rc and the stderr tail as evidence — no numbers invented.
* loudness (only when media exists): ffmpeg ebur128 integrated
  loudness + true peak, parsed like
  app/services/media_quality.py; pass band [-24, -10] LUFS and true
  peak <= -1.0 dBFS (held_render_qa constants).
* watermark (only when media exists): ffprobe format-comment marker
  ``vyralx-provenance:<id>`` presence, as in held_render_qa.
* BGM (only when media exists): source candidates carry no ASS
  dialogue timings, so the held-render voiced/gap split cannot run;
  the runner measures volumedetect mean/max volume and silence
  intervals and reports UNMEASURED_NO_ASS with those stats — the bed
  cannot be separated from the voice by this method (held_render_qa's
  unmeasured case), never a fabricated pass.
* loop safety: this script only reads. It never publishes, renders,
  uploads, or touches any service. Downloads land in a scratch
  workdir the caller owns.

Usage:
    python3 qa_gate_runner.py --pool TASK-P11-16-POOL.json \
        --cookies VyralX/data/youtube_cookies.txt \
        --yt-dlp /opt/friday_universe/venv/bin/yt-dlp \
        --out qa_gate_results.json
"""
from __future__ import annotations

import argparse
import datetime
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

LOUDNESS_MIN_LUFS = -24.0
LOUDNESS_MAX_LUFS = -10.0
TRUE_PEAK_MAX_DBFS = -1.0
SILENCE_FLOOR_DBFS = -45.0

_LOUDNESS_RE = re.compile(r"\bI:\s*([-+]?\d+(?:\.\d+)?)\s*LUFS\b", re.IGNORECASE)
_TRUE_PEAK_RE = re.compile(r"\bPeak:\s*([-+]?\d+(?:\.\d+)?)\s*dBFS\b", re.IGNORECASE)
_MEAN_VOLUME_RE = re.compile(r"mean_volume:\s*([-+]?\d+(?:\.\d+)?)\s*dB")
_MAX_VOLUME_RE = re.compile(r"max_volume:\s*([-+]?\d+(?:\.\d+)?)\s*dB")
_SILENCE_START_RE = re.compile(r"silence_start:\s*(-?\d+(?:\.\d+)?)")
_SILENCE_END_RE = re.compile(
    r"silence_end:\s*(-?\d+(?:\.\d+)?)\s*\|\s*silence_duration:\s*(-?\d+(?:\.\d+)?)"
)

CommandRunner = Callable[..., subprocess.CompletedProcess]


def _default_runner(cmd: list[str], timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def parse_list_subs(text: str) -> dict[str, Any]:
    """Count automatic-caption and uploaded-subtitle language rows.

    yt-dlp prints one section per kind: a header line
    ``Available automatic captions for <id>:`` (or ``Available
    subtitles for <id>:``), a column header row, then one row per
    language. Absence is printed as ``<id> has no automatic
    captions`` / ``<id> has no subtitles``.
    """
    auto_count = 0
    uploaded_count = 0
    section: str | None = None
    for raw in text.splitlines():
        line = raw.strip()
        low = line.lower()
        # yt-dlp prefixes these headers with "[info] " on stdout.
        if "available automatic captions" in low:
            section = "auto"
            continue
        if "available subtitles" in low:
            section = "uploaded"
            continue
        if "has no automatic captions" in low or "has no subtitles" in low:
            section = None
            continue
        if section is None or not line:
            continue
        if line.startswith("Language"):
            continue
        # A language row starts with a language code token.
        if re.match(r"^[A-Za-z]{2,3}(-[A-Za-z0-9]+)?\s+\S", line):
            if section == "auto":
                auto_count += 1
            else:
                uploaded_count += 1
    return {
        "auto_count": auto_count,
        "uploaded_count": uploaded_count,
        "auto_present": auto_count > 0,
        "uploaded_present": uploaded_count > 0,
    }


def caption_gate(
    video_id: str,
    yt_dlp: str,
    cookies: str | None,
    timeout: float,
    runner: CommandRunner = _default_runner,
) -> dict[str, Any]:
    cmd = [yt_dlp, "--list-subs", "--no-warnings"]
    if cookies:
        cmd += ["--cookies", cookies]
    cmd.append(f"https://www.youtube.com/watch?v={video_id}")
    try:
        proc = runner(cmd, timeout)
    except subprocess.TimeoutExpired:
        return {"status": "FAILED", "reason": "list_subs_timeout", "rc": None}
    if proc.returncode != 0:
        return {
            "status": "FAILED",
            "reason": "list_subs_nonzero_exit",
            "rc": proc.returncode,
            "stderr_tail": (proc.stderr or "")[-500:],
        }
    counts = parse_list_subs(proc.stdout or "")
    return {"status": "MEASURED", "rc": 0, **counts}


def download_media(
    video_id: str,
    yt_dlp: str,
    cookies: str | None,
    workdir: Path,
    timeout: float,
    runner: CommandRunner = _default_runner,
) -> dict[str, Any]:
    """TASK-VYR-056 proof command, verbatim format selection."""
    out_template = str(workdir / f"{video_id}.%(ext)s")
    cmd = [yt_dlp, "--remote-components", "ejs:github", "--no-warnings"]
    if cookies:
        cmd += ["--cookies", cookies]
    cmd += [
        "-f", "bv*[height<=1080]+ba/b[height<=1080]",
        "--merge-output-format", "mp4",
        "-o", out_template,
        f"https://www.youtube.com/watch?v={video_id}",
    ]
    try:
        proc = runner(cmd, timeout)
    except subprocess.TimeoutExpired:
        return {"rc": None, "media_path": None, "reason": "download_timeout"}
    media = sorted(workdir.glob(f"{video_id}.*"))
    media = [m for m in media if m.suffix.lower() in {".mp4", ".mkv", ".webm", ".m4a"}]
    return {
        "rc": proc.returncode,
        "media_path": str(media[0]) if media else None,
        "stderr_tail": (proc.stderr or "")[-800:],
        "stdout_tail": (proc.stdout or "")[-400:],
    }


def parse_ebur128(text: str) -> dict[str, Any]:
    loud = _LOUDNESS_RE.findall(text)
    peak = _TRUE_PEAK_RE.findall(text)
    return {
        "integrated_loudness_lufs": float(loud[-1]) if loud else None,
        "true_peak_dbfs": float(peak[-1]) if peak else None,
    }


def loudness_gate(
    media_path: str,
    ffmpeg: str,
    timeout: float,
    runner: CommandRunner = _default_runner,
) -> dict[str, Any]:
    cmd = [
        ffmpeg, "-hide_banner", "-nostats", "-i", media_path,
        "-af", "ebur128=peak=true:framelog=verbose", "-f", "null", "-",
    ]
    try:
        proc = runner(cmd, timeout)
    except subprocess.TimeoutExpired:
        return {"status": "FAILED", "reason": "ffmpeg_timeout"}
    metrics = parse_ebur128((proc.stderr or "") + (proc.stdout or ""))
    loud = metrics["integrated_loudness_lufs"]
    peak = metrics["true_peak_dbfs"]
    if loud is None or peak is None:
        return {"status": "UNMEASURED", "reason": "ebur128_metrics_missing", **metrics}
    passed = LOUDNESS_MIN_LUFS <= loud <= LOUDNESS_MAX_LUFS and peak <= TRUE_PEAK_MAX_DBFS
    return {"status": "MEASURED", "passed": passed, **metrics}


def watermark_gate(
    media_path: str,
    ffprobe: str,
    timeout: float,
    runner: CommandRunner = _default_runner,
) -> dict[str, Any]:
    cmd = [
        ffprobe, "-v", "quiet", "-print_format", "json",
        "-show_format", media_path,
    ]
    try:
        proc = runner(cmd, timeout)
    except subprocess.TimeoutExpired:
        return {"status": "FAILED", "reason": "ffprobe_timeout"}
    if proc.returncode != 0:
        return {"status": "FAILED", "reason": "ffprobe_nonzero_exit", "rc": proc.returncode}
    try:
        tags = json.loads(proc.stdout or "{}").get("format", {}).get("tags", {}) or {}
    except json.JSONDecodeError:
        return {"status": "FAILED", "reason": "ffprobe_output_unparseable"}
    comment = str(tags.get("comment", ""))
    marker = comment.startswith("vyralx-provenance:")
    return {
        "status": "MEASURED",
        "passed": marker,
        "provenance_marker_present": marker,
        "format_comment": comment[:120] if comment else None,
    }


def bgm_gate(
    media_path: str,
    ffmpeg: str,
    timeout: float,
    runner: CommandRunner = _default_runner,
) -> dict[str, Any]:
    """Source media has no ASS timings: measure stats, stay unmeasured."""
    cmd = [
        ffmpeg, "-hide_banner", "-nostats", "-i", media_path,
        "-af", f"volumedetect,silencedetect=n={SILENCE_FLOOR_DBFS:.0f}dB:d=1.0",
        "-f", "null", "-",
    ]
    try:
        proc = runner(cmd, timeout)
    except subprocess.TimeoutExpired:
        return {"status": "FAILED", "reason": "ffmpeg_timeout"}
    if proc.returncode != 0:
        return {
            "status": "FAILED",
            "reason": "ffmpeg_nonzero_exit",
            "rc": proc.returncode,
            "stderr_tail": (proc.stderr or "")[-500:],
        }
    text = (proc.stderr or "") + (proc.stdout or "")
    mean = _MEAN_VOLUME_RE.search(text)
    peak = _MAX_VOLUME_RE.search(text)
    silences = [
        {"start": float(s), "end": float(e), "duration": float(d)}
        for (s, (e, d)) in zip(_SILENCE_START_RE.findall(text), _SILENCE_END_RE.findall(text))
    ]
    return {
        "status": "UNMEASURED_NO_ASS",
        "reason": "no ASS dialogue timings on source media; bed cannot be "
                  "separated from voice by this method",
        "mean_volume_db": float(mean.group(1)) if mean else None,
        "max_volume_db": float(peak.group(1)) if peak else None,
        "silence_intervals": silences,
    }


def run_candidate(
    candidate: dict[str, Any],
    yt_dlp: str,
    cookies: str | None,
    workdir: Path,
    timeout: float,
    ffmpeg: str = "ffmpeg",
    ffprobe: str = "ffprobe",
    runner: CommandRunner = _default_runner,
) -> dict[str, Any]:
    video_id = str(candidate.get("id") or candidate.get("video_id") or "")
    result: dict[str, Any] = {
        "id": video_id,
        "title": candidate.get("title"),
        "gates": {},
    }
    result["gates"]["caption_track"] = caption_gate(video_id, yt_dlp, cookies, timeout, runner)
    dl = download_media(video_id, yt_dlp, cookies, workdir, timeout, runner)
    result["download"] = {k: v for k, v in dl.items()}
    media = dl.get("media_path")
    if not media:
        blocked = {
            "status": "BLOCKED",
            "reason": "no media file: TASK-VYR-056 download path failure",
            "download_rc": dl.get("rc"),
        }
        result["gates"]["bgm"] = dict(blocked)
        result["gates"]["watermark"] = dict(blocked)
        result["gates"]["loudness"] = dict(blocked)
        return result
    result["gates"]["loudness"] = loudness_gate(media, ffmpeg, timeout, runner)
    result["gates"]["watermark"] = watermark_gate(media, ffprobe, timeout, runner)
    result["gates"]["bgm"] = bgm_gate(media, ffmpeg, timeout, runner)
    return result


def load_pool(path: str) -> list[dict[str, Any]]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict):
        return list(data.get("candidates", []))
    if isinstance(data, list):
        return data
    raise ValueError("pool JSON must be an object with 'candidates' or a list")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="VyralX machine QA-gate runner (TASK-P11-13)")
    ap.add_argument("--pool", help="pool JSON path (candidates list)")
    ap.add_argument("--ids", help="comma-separated video ids (alternative to --pool)")
    ap.add_argument("--cookies", default=None, help="yt-dlp cookie jar path")
    ap.add_argument("--yt-dlp", default="yt-dlp")
    ap.add_argument("--ffmpeg", default="ffmpeg")
    ap.add_argument("--ffprobe", default="ffprobe")
    ap.add_argument("--workdir", default="/tmp/qa_gate_runner")
    ap.add_argument("--out", default="qa_gate_results.json")
    ap.add_argument("--timeout", type=float, default=180.0)
    args = ap.parse_args(argv)

    if args.pool:
        candidates = load_pool(args.pool)
    elif args.ids:
        candidates = [{"id": i.strip()} for i in args.ids.split(",") if i.strip()]
    else:
        ap.error("one of --pool or --ids is required")

    workdir = Path(args.workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    started = datetime.datetime.now(datetime.timezone.utc)
    results = []
    for cand in candidates:
        res = run_candidate(
            cand, args.yt_dlp, args.cookies, workdir, args.timeout,
            ffmpeg=args.ffmpeg, ffprobe=args.ffprobe,
        )
        results.append(res)
        g = res["gates"]
        cap = g["caption_track"]
        print(
            f"{res['id']}: caption={cap.get('status')}"
            f"({cap.get('auto_count')}/{cap.get('uploaded_count')}) "
            f"download_rc={res['download'].get('rc')} "
            f"bgm={g['bgm']['status']} watermark={g['watermark']['status']} "
            f"loudness={g['loudness']['status']}"
        )
    payload = {
        "task": "TASK-P11-13",
        "runner": "VyralX/scripts/qa_gate_runner.py",
        "started_at": started.isoformat(),
        "finished_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "candidates": results,
    }
    Path(args.out).write_text(json.dumps(payload, indent=1), encoding="utf-8")
    print(f"wrote {args.out} ({len(results)} candidates)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
