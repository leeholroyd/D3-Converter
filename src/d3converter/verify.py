"""Check the output before it replaces the original."""
from __future__ import annotations

import subprocess
from pathlib import Path

from .plan import Plan
from .probe import MediaInfo, probe


class VerifyError(Exception):
    pass


def verify(src: MediaInfo, out: Path, plan: Plan, cfg: dict) -> MediaInfo:
    new = probe(str(out))
    if plan.reencode and new.size >= src.size:
        raise VerifyError(f"output not smaller ({new.size} >= {src.size})")
    if not plan.reencode and new.size > src.size * cfg.get("remux_size_tolerance", 1.01):
        raise VerifyError("remux output larger than expected")
    if abs(new.duration - src.duration) > cfg.get("duration_tolerance_seconds", 2):
        raise VerifyError(f"duration mismatch {new.duration:.1f}s vs {src.duration:.1f}s")
    if len(new.of("audio")) != len(plan.keep_audio) or len(new.of("subtitle")) != len(plan.keep_subs):
        raise VerifyError("stream counts don't match plan")
    if not new.video or (plan.reencode and new.video.codec != "hevc"):
        raise VerifyError("output video stream missing or not HEVC")
    proc = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out), "-f", "null", "-"],
                          capture_output=True, text=True)
    if proc.returncode != 0 or proc.stderr.strip():
        raise VerifyError(f"decode errors: {proc.stderr[-1000:]}")
    return new
