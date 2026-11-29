"""Build and run the ffmpeg command."""
from __future__ import annotations

import logging
import subprocess
import tempfile
import time
from pathlib import Path

from .plan import Plan
from .probe import MediaInfo

log = logging.getLogger(__name__)
DEVICE = "/dev/dri/renderD128"


def temp_path(src: str) -> Path:
    p = Path(src)
    return p.with_name(p.stem + ".d3tmp.mkv")


def build_cmd(info: MediaInfo, plan: Plan, out: Path, video_cfg: dict, encoder: str) -> list[str]:
    cmd = ["ffmpeg", "-v", "error", "-nostats", "-progress", "pipe:1", "-y"]
    if plan.reencode and encoder == "hevc_qsv":
        cmd += ["-init_hw_device", f"qsv=hw:{DEVICE}", "-filter_hw_device", "hw"]
    elif plan.reencode and encoder == "hevc_vaapi":
        cmd += ["-vaapi_device", DEVICE]
    cmd += ["-i", info.path, "-map", f"0:{info.video.index}"]
    for i in plan.keep_audio + plan.keep_subs:
        cmd += ["-map", f"0:{i}"]
    cmd += ["-map_chapters", "0", "-map_metadata", "0"]

    if plan.reencode:
        ten_bit = video_cfg.get("ten_bit", True)
        if encoder == "hevc_qsv":
            fmt = "p010le" if ten_bit else "nv12"
            cmd += ["-vf", f"format={fmt},hwupload=extra_hw_frames=64",
                    "-c:v", "hevc_qsv", "-preset", video_cfg.get("preset", "slow"),
                    "-global_quality", str(video_cfg.get("global_quality", 22)),
                    "-look_ahead_depth", "40"]
        else:
            fmt = "p010" if ten_bit else "nv12"
            cmd += ["-vf", f"format={fmt},hwupload", "-c:v", "hevc_vaapi",
                    "-rc_mode", "ICQ", "-global_quality", str(video_cfg.get("global_quality", 22))]
        cmd += ["-profile:v", "main10" if ten_bit else "main"]
    else:
        cmd += ["-c:v", "copy"]

    cmd += ["-c:a", "copy", "-c:s", "copy", "-metadata", "D3_PROCESSED=1", "-f", "matroska", str(out)]
    return cmd


def run(info: MediaInfo, plan: Plan, video_cfg: dict, on_progress=None) -> Path:
    out = temp_path(info.path)
    primary = video_cfg.get("encoder", "hevc_qsv")
    encoders = [primary] + ([e for e in ("hevc_qsv", "hevc_vaapi") if e != primary] if plan.reencode else [])
    last_err = None
    for enc in encoders:
        cmd = build_cmd(info, plan, out, video_cfg, enc)
        log.info("%s with %s: %s", "encoding" if plan.reencode else "remuxing", enc, " ".join(cmd))
        returncode, stderr = _run_with_progress(cmd, info.duration, on_progress=on_progress)
        if returncode == 0:
            return out
        last_err = stderr[-2000:]
        log.warning("%s failed: %s", enc, last_err)
        out.unlink(missing_ok=True)
    raise RuntimeError(f"encode failed: {last_err}")


def _fmt(seconds: float) -> str:
    seconds = int(max(seconds, 0))
    return f"{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def _run_with_progress(cmd: list[str], duration: float, every: float = 30.0,
                       on_progress=None, ui_every: float = 5.0) -> tuple[int, str]:
    """Run ffmpeg, logging percent / fps / speed / ETA about every `every` seconds
    and calling on_progress(percent, eta) about every `ui_every` seconds."""
    with tempfile.TemporaryFile(mode="w+") as err:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err, text=True)
        stats: dict[str, str] = {}
        started = last = last_ui = time.monotonic()
        for line in proc.stdout:
            key, _, value = line.strip().partition("=")
            stats[key] = value
            if key != "progress":
                continue
            now = time.monotonic()
            log_due = value == "end" or now - last >= every
            ui_due = on_progress and (value == "end" or now - last_ui >= ui_every)
            if not (log_due or ui_due):
                continue
            try:
                done = int(stats.get("out_time_us", "0") or 0) / 1e6
            except ValueError:
                done = 0.0
            pct = 100 * done / duration if duration else 0
            elapsed = now - started
            eta = elapsed * (duration - done) / done if done > 0 else 0
            if ui_due:
                last_ui = now
                on_progress(round(min(pct, 100.0), 1), _fmt(eta))
            if not log_due:
                continue
            last = now
            log.info("progress %5.1f%%  %s / %s  fps=%s speed=%s  elapsed %s  ETA %s",
                     pct, _fmt(done), _fmt(duration), stats.get("fps", "?"),
                     stats.get("speed", "?").strip(), _fmt(elapsed), _fmt(eta))
        proc.wait()
        err.seek(0)
        return proc.returncode, err.read()
