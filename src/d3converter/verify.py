"""Check the output before it replaces the original."""
from __future__ import annotations

import logging
import subprocess
from pathlib import Path

from .encode import DEVICE
from .plan import Plan
from .probe import MediaInfo, probe

log = logging.getLogger(__name__)


class VerifyError(Exception):
    pass


class TooLittleSaving(VerifyError):
    """The re-encode plays fine but is not enough smaller to be worth the generation loss."""


def _decode_check(out: Path) -> str:
    """Decode the whole video stream; return ffmpeg's errors ('' if clean).

    Tries the iGPU decoder first (HEVC 10-bit is native on Gen9), then the CPU.
    Audio is copied untouched, so only the video is decoded.
    """
    hw = ["ffmpeg", "-v", "error", "-init_hw_device", f"qsv=hw:{DEVICE}", "-hwaccel", "qsv",
          "-hwaccel_device", "hw", "-hwaccel_output_format", "qsv", "-c:v", "hevc_qsv",
          "-i", str(out), "-map", "0:v:0", "-f", "null", "-"]
    sw = ["ffmpeg", "-v", "error", "-i", str(out), "-map", "0:v:0", "-f", "null", "-"]
    err = ""
    for name, cmd in (("iGPU", hw), ("CPU", sw)):
        proc = subprocess.run(cmd, capture_output=True, text=True)
        err = "" if proc.returncode == 0 and not proc.stderr.strip() else (proc.stderr.strip() or "exit %d" % proc.returncode)
        if not err:
            log.info("decode check passed (%s)", name)
            return ""
        log.warning("decode check on %s reported: %s", name, err[-500:])
    return err


def _read_check(out: Path) -> str:
    """Read every packet without decoding: enough for a stream-copy remux."""
    proc = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out), "-map", "0:v", "-map", "0:a?", "-map", "0:s?", "-c", "copy", "-f", "null", "-"],
                          capture_output=True, text=True)
    return "" if proc.returncode == 0 else (proc.stderr.strip() or "exit %d" % proc.returncode)


def verify(src: MediaInfo, out: Path, plan: Plan, cfg: dict) -> MediaInfo:
    new = probe(str(out))
    min_saving = cfg.get("min_saving", 0.10)
    if plan.reencode and src.size and new.size > src.size * (1 - min_saving):
        raise TooLittleSaving(f"re-encode only {100 * (1 - new.size / src.size):.0f}% smaller "
                              f"(minimum {100 * min_saving:.0f}%)")
    if not plan.reencode and new.size > src.size * cfg.get("remux_size_tolerance", 1.01):
        raise VerifyError("remux output larger than expected")
    if abs(new.duration - src.duration) > cfg.get("duration_tolerance_seconds", 2):
        raise VerifyError(f"duration mismatch {new.duration:.1f}s vs {src.duration:.1f}s")
    if len(new.of("audio")) != len(plan.keep_audio) or len(new.of("subtitle")) != len(plan.keep_subs):
        raise VerifyError("stream counts don't match plan")
    if not new.video or (plan.reencode and new.video.codec != "hevc"):
        raise VerifyError("output video stream missing or not HEVC")
    err = _decode_check(out) if plan.reencode else _read_check(out)
    if err:
        raise VerifyError(f"decode errors: {err[-1000:]}")
    return new
