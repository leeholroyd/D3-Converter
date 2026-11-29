"""Build and run the ffmpeg command."""
from __future__ import annotations

import logging
import subprocess
import tempfile
import time
from pathlib import Path

from .plan import Plan
from .probe import MediaInfo, Stream

log = logging.getLogger(__name__)
DEVICE = "/dev/dri/renderD128"

# Decoders the Gen9 (Coffee Lake) media engine handles, and the pixel formats it can decode for each.
QSV_DECODERS = {
    "h264": ("h264_qsv", {"yuv420p", "yuvj420p"}),
    "hevc": ("hevc_qsv", {"yuv420p", "yuvj420p", "yuv420p10le"}),
    "mpeg2video": ("mpeg2_qsv", {"yuv420p"}),
    "vc1": ("vc1_qsv", {"yuv420p"}),
    "vp9": ("vp9_qsv", {"yuv420p", "yuv420p10le"}),
}
INTERLACED = {"tt", "bb", "tb", "bt"}

# Encode paths, best first. "qsv_full" keeps decode, 10-bit conversion and encode on the iGPU;
# "qsv" decodes on the CPU and uploads; "vaapi" is the last resort.
PATHS = ("qsv_full", "qsv", "vaapi")


def temp_path(src: str) -> Path:
    """Hidden file with a non-video extension, so Plex and Sonarr/Radarr ignore it mid-encode."""
    p = Path(src)
    return p.with_name(f".{p.stem}.d3tmp")


def qsv_decoder(v: Stream | None) -> str | None:
    """The iGPU decoder for this video stream, or None if it must be decoded on the CPU."""
    if not v or v.codec not in QSV_DECODERS:
        return None
    dec, fmts = QSV_DECODERS[v.codec]
    if v.raw.get("pix_fmt") not in fmts or v.raw.get("field_order") in INTERLACED:
        return None
    return dec


def encode_paths(info: MediaInfo, plan: Plan, video_cfg: dict) -> list[str]:
    if not plan.reencode:
        return ["copy"]
    primary = video_cfg.get("encoder", "hevc_qsv")
    paths = ["vaapi", "qsv_full", "qsv"] if primary == "hevc_vaapi" else list(PATHS)
    if not qsv_decoder(info.video):
        paths.remove("qsv_full")
    return paths


def build_cmd(info: MediaInfo, plan: Plan, out: Path, video_cfg: dict, path: str) -> list[str]:
    ten_bit = video_cfg.get("ten_bit", True)
    q = str(video_cfg.get("global_quality", 22))
    cmd = ["ffmpeg", "-v", "error", "-nostats", "-progress", "pipe:1", "-y"]
    if path == "qsv_full":
        cmd += ["-init_hw_device", f"qsv=hw:{DEVICE}", "-filter_hw_device", "hw",
                "-hwaccel", "qsv", "-hwaccel_device", "hw", "-hwaccel_output_format", "qsv",
                "-c:v", qsv_decoder(info.video)]
    elif path == "qsv":
        cmd += ["-init_hw_device", f"qsv=hw:{DEVICE}", "-filter_hw_device", "hw"]
    elif path == "vaapi":
        cmd += ["-vaapi_device", DEVICE]
    cmd += ["-i", info.path, "-map", f"0:{info.video.index}"]
    for i in plan.keep_audio + plan.keep_subs:
        cmd += ["-map", f"0:{i}"]
    cmd += ["-map", "0:t?", "-map_chapters", "0", "-map_metadata", "0"]

    if path in ("qsv_full", "qsv"):
        if path == "qsv_full":
            vf = f"vpp_qsv=format={'p010' if ten_bit else 'nv12'}"
        else:
            vf = f"format={'p010le' if ten_bit else 'nv12'},hwupload=extra_hw_frames=64"
        cmd += ["-vf", vf, "-c:v", "hevc_qsv", "-preset", video_cfg.get("preset", "slow"), "-global_quality", q]
    elif path == "vaapi":
        cmd += ["-vf", f"format={'p010' if ten_bit else 'nv12'},hwupload", "-c:v", "hevc_vaapi",
                "-rc_mode", "ICQ", "-global_quality", q]
    else:
        cmd += ["-c:v", "copy"]
    if path != "copy":
        cmd += ["-profile:v", "main10" if ten_bit else "main"]

    cmd += ["-c:a", "copy", "-c:s", "copy", "-c:t", "copy"]
    # MP4 text subtitles (mov_text) can't be stored in MKV as-is; convert those to SRT.
    for n, i in enumerate(plan.keep_subs):
        if info.stream(i).codec == "mov_text":
            cmd += [f"-c:s:{n}", "srt"]
    cmd += ["-metadata", "D3_PROCESSED=1", "-f", "matroska", str(out)]
    return cmd


def run(info: MediaInfo, plan: Plan, video_cfg: dict, on_progress=None) -> Path:
    out = temp_path(info.path)
    last_err = None
    for path in encode_paths(info, plan, video_cfg):
        cmd = build_cmd(info, plan, out, video_cfg, path)
        log.info("%s via %s: %s", "encoding" if plan.reencode else "remuxing", path, " ".join(cmd))
        returncode, stderr = _run_with_progress(cmd, info.duration, on_progress=on_progress)
        if returncode == 0:
            return out
        last_err = stderr[-2000:]
        log.warning("%s failed: %s", path, last_err)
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
