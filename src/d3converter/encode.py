"""Build and run the ffmpeg command."""
from __future__ import annotations

import logging
import subprocess
from pathlib import Path

from .plan import Plan
from .probe import MediaInfo

log = logging.getLogger(__name__)
DEVICE = "/dev/dri/renderD128"


def temp_path(src: str) -> Path:
    p = Path(src)
    return p.with_name(p.stem + ".d3tmp.mkv")


def build_cmd(info: MediaInfo, plan: Plan, out: Path, video_cfg: dict, encoder: str) -> list[str]:
    cmd = ["ffmpeg", "-v", "error", "-stats", "-y"]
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


def run(info: MediaInfo, plan: Plan, video_cfg: dict) -> Path:
    out = temp_path(info.path)
    primary = video_cfg.get("encoder", "hevc_qsv")
    encoders = [primary] + ([e for e in ("hevc_qsv", "hevc_vaapi") if e != primary] if plan.reencode else [])
    last_err = None
    for enc in encoders:
        cmd = build_cmd(info, plan, out, video_cfg, enc)
        log.info("running: %s", " ".join(cmd))
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode == 0:
            return out
        last_err = proc.stderr[-2000:]
        log.warning("%s failed: %s", enc, last_err)
        out.unlink(missing_ok=True)
    raise RuntimeError(f"encode failed: {last_err}")
