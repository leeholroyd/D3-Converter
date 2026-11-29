"""Process one file end to end."""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import encode, language
from .arr import Arr
from .config import Settings
from .plan import make_plan
from .probe import probe
from .jobs import Queue
from .verify import VerifyError, verify

log = logging.getLogger(__name__)


@dataclass
class Result:
    status: str
    detail: str
    size_before: int | None = None
    size_after: int | None = None
    dry_run: bool = False


Report = Callable[..., None]

# The six steps shown in the UI. "remux" is step 4 when the video is already HEVC.
STEPS = ["probe", "audio", "subtitles", "encode", "verify", "replace"]


def _noop(*_a, **_k) -> None:
    pass


def process(path: str, s: Settings, report: Report = _noop) -> Result:
    """Process one file. Does not talk to Sonarr/Radarr. `report(stage, progress, note)` gets live updates;
    stage is one of STEPS (encode/remux share step 4)."""
    log.info("probing %s", path)
    report("probe")
    info = probe(path)
    log.info("found %d audio, %d subtitle tracks; video %s, %.0f min, %.2f GB",
             len(info.of("audio")), len(info.of("subtitle")), info.video.codec if info.video else "none",
             info.duration / 60, info.size / 1e9)
    if info.already_processed:
        return Result("skipped", "already processed", info.size)

    log.info("detecting audio languages (Whisper)")
    n_audio = len(info.of("audio"))
    report("audio", None, f"{n_audio} track{'s' if n_audio != 1 else ''} to check")
    a = s.raw.get("audio", {})
    audio_langs = language.detect_audio(
        info, a.get("whisper_model", "small"), a.get("english_threshold", 0.6),
        a.get("sample_seconds", 30), a.get("sample_points", [0.1, 0.4, 0.7]),
        on_track=lambda i, n: report("audio", 100 * i / n, f"track {i + 1} of {n}"))
    log.info("detecting subtitle languages")
    report("subtitles", None, f"{len(info.of('subtitle'))} tracks to check")
    sub_langs = language.detect_subtitles(info)
    plan = make_plan(info, audio_langs, sub_langs)
    log.info("plan for %s: %s", path, plan)

    if plan.no_english_audio:
        return Result("no_english", plan.reason, info.size)
    if plan.nothing_to_do:
        return Result("skipped", plan.reason, info.size)

    stage = "encode" if plan.reencode else "remux"
    report(stage, 0.0, "starting")
    out = encode.run(info, plan, s.raw.get("video", {}),
                     on_progress=lambda pct, eta: report(stage, pct, f"ETA {eta}"))
    log.info("verifying output (full decode check, this takes a few minutes)")
    report("verify", None, "full decode check")
    try:
        new = verify(info, out, plan, s.raw.get("verify", {}))
    except VerifyError as e:
        out.unlink(missing_ok=True)
        return Result("failed", f"verify: {e}", info.size)

    saved = 100 * (1 - new.size / info.size) if info.size else 0
    detail = f"{info.size/1e9:.2f} GB -> {new.size/1e9:.2f} GB ({saved:.0f}% smaller)"
    if s.dry_run:
        out.unlink(missing_ok=True)
        return Result("done", "DRY RUN: " + detail, info.size, new.size, dry_run=True)

    report("replace", None, "swapping in the new file")
    src = Path(path)
    final = src.with_suffix(".mkv")
    os.replace(out, final)
    if final != src:
        src.unlink(missing_ok=True)
    return Result("done", detail, info.size, new.size)


def _arr(s: Settings, source: str) -> Arr | None:
    if source == "sonarr" and s.sonarr_url:
        return Arr("sonarr", s.sonarr_url, s.sonarr_key)
    if source == "radarr" and s.radarr_url:
        return Arr("radarr", s.radarr_url, s.radarr_key)
    return None


def loop(q: Queue, s: Settings) -> None:
    while True:
        job = q.next()
        if not job:
            time.sleep(5)
            continue
        payload = json.loads(job["payload"])
        report = lambda stage, progress=None, note="", _id=job["id"]: q.set_stage(_id, stage, progress, note)
        try:
            res = process(job["path"], s, report)
            arr = _arr(s, job["source"])
            if arr and not s.dry_run:
                if res.status == "done":
                    report("replace", None, f"asking {job['source'].title()} to rescan")
                    arr.rescan(payload["item_id"])
                elif res.status == "no_english" and s.get("no_english_audio", "action", "fail_and_research") == "fail_and_research":
                    arr.fail_and_research(payload["item_id"], payload["file_id"],
                                          payload.get("download_id"), payload.get("episode_ids"))
                    res.detail += "; deleted, blocklisted and re-searched"
        except Exception as e:  # noqa: BLE001
            log.exception("job %s failed", job["id"])
            res = Result("failed", str(e)[:1000])
        log.info("job %s %s: %s", job["id"], res.status, res.detail)
        q.finish(job["id"], res.status, res.detail, res.size_before, res.size_after, res.dry_run)
