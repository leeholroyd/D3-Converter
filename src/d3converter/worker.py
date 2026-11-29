"""Process one file end to end."""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

from . import encode, language
from .arr import Arr
from .config import Settings
from .plan import make_plan
from .probe import probe
from .jobs import Queue
from .verify import VerifyError, verify

log = logging.getLogger(__name__)


def process(path: str, s: Settings) -> tuple[str, str]:
    """Returns (status, detail). Does not talk to Sonarr/Radarr."""
    log.info("probing %s", path)
    info = probe(path)
    log.info("found %d audio, %d subtitle tracks; video %s, %.0f min, %.2f GB",
             len(info.of("audio")), len(info.of("subtitle")), info.video.codec if info.video else "none",
             info.duration / 60, info.size / 1e9)
    if info.already_processed:
        return "skipped", "already processed"

    log.info("detecting audio languages (Whisper)")
    a = s.raw.get("audio", {})
    audio_langs = language.detect_audio(info, a.get("whisper_model", "small"), a.get("english_threshold", 0.6),
                                        a.get("sample_seconds", 30), a.get("sample_points", [0.1, 0.4, 0.7]))
    log.info("detecting subtitle languages")
    sub_langs = {st.index: language.detect_subtitle(info, st) for st in info.of("subtitle")}
    plan = make_plan(info, audio_langs, sub_langs)
    log.info("plan for %s: %s", path, plan)

    if plan.no_english_audio:
        return "no_english", plan.reason
    if plan.nothing_to_do:
        return "skipped", plan.reason

    out = encode.run(info, plan, s.raw.get("video", {}))
    log.info("verifying output (full decode check, this takes a few minutes)")
    try:
        new = verify(info, out, plan, s.raw.get("verify", {}))
    except VerifyError as e:
        out.unlink(missing_ok=True)
        return "failed", f"verify: {e}"

    saved = 100 * (1 - new.size / info.size) if info.size else 0
    detail = f"{info.size/1e9:.2f} GB -> {new.size/1e9:.2f} GB ({saved:.0f}% smaller)"
    if s.dry_run:
        out.unlink(missing_ok=True)
        return "done", "DRY RUN " + detail

    src = Path(path)
    final = src.with_suffix(".mkv")
    os.replace(out, final)
    if final != src:
        src.unlink(missing_ok=True)
    return "done", detail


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
        try:
            status, detail = process(job["path"], s)
            arr = _arr(s, job["source"])
            if arr and not s.dry_run:
                if status == "done":
                    arr.rescan(payload["item_id"])
                elif status == "no_english" and s.get("no_english_audio", "action", "fail_and_research") == "fail_and_research":
                    arr.fail_and_research(payload["item_id"], payload["file_id"],
                                          payload.get("download_id"), payload.get("episode_ids"))
                    detail += "; deleted, blocklisted and re-searched"
        except Exception as e:  # noqa: BLE001
            log.exception("job %s failed", job["id"])
            status, detail = "failed", str(e)[:1000]
        log.info("job %s %s: %s", job["id"], status, detail)
        q.finish(job["id"], status, detail)
