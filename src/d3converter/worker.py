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
from .plan import DEFAULT_SKIP_CODECS, make_plan
from .probe import probe
from .jobs import Queue
from .verify import TooLittleSaving, VerifyError, verify

log = logging.getLogger(__name__)


@dataclass
class Result:
    status: str
    detail: str
    size_before: int | None = None
    size_after: int | None = None
    dry_run: bool = False


Report = Callable[..., None]
Found = Callable[[str, object], None]

# The six steps shown in the UI. "remux" is step 4 when the video is already HEVC.
STEPS = ["probe", "audio", "subtitles", "encode", "verify", "replace"]


def _noop(*_a, **_k) -> None:
    pass


def _track(st) -> dict:
    """One audio or subtitle track as shown in the UI."""
    raw = st.raw
    return {"index": st.index, "codec": st.codec, "tag": st.language, "title": st.title,
            "channels": raw.get("channels"), "forced": bool(raw.get("disposition", {}).get("forced")),
            "text": st.is_text_sub, "verdict": "pending", "heard": "", "keep": None}


def _video_found(info) -> dict:
    v = info.video
    out = {"duration_min": round(info.duration / 60), "size": info.size,
           "audio": len(info.of("audio")), "subtitles": len(info.of("subtitle"))}
    if v:
        out.update(codec=CODEC_NAMES.get(v.codec, v.codec.upper()), width=v.raw.get("width"),
                   height=v.raw.get("height"), ten_bit="10" in (v.raw.get("pix_fmt") or ""),
                   hdr=v.raw.get("color_transfer") in ("smpte2084", "arib-std-b67"),
                   dolby_vision=info.is_dolby_vision)
    return out


def process(path: str, s: Settings, report: Report = _noop, found: Found = _noop) -> Result:
    """Process one file. Does not talk to Sonarr/Radarr. `report(stage, progress, note)` gets live updates;
    stage is one of STEPS (encode/remux share step 4). `found(step, value)` records what a step found
    (video details, every track with its language and whether it is kept) for the UI."""
    log.info("probing %s", path)
    report("probe")
    info = probe(path)
    found("probe", _video_found(info))
    audio_rows = {st.index: _track(st) for st in info.of("audio")}
    sub_rows = {st.index: _track(st) for st in info.of("subtitle")}
    found("audio", list(audio_rows.values()))
    found("subtitles", list(sub_rows.values()))

    def audio_done(index, verdict, heard):
        audio_rows[index].update(verdict=verdict, heard=heard)
        found("audio", list(audio_rows.values()))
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
        on_track=lambda i, n: report("audio", 100 * i / n, f"track {i + 1} of {n}"), on_result=audio_done)
    log.info("detecting subtitle languages")
    report("subtitles", None, f"{len(info.of('subtitle'))} tracks to check")
    heard: dict[int, str] = {}
    sub_langs = language.detect_subtitles(info, s.get("subtitles", "keep_untagged_image_subs", False), heard)
    plan = make_plan(info, audio_langs, sub_langs,
                     tuple(s.get("video", "skip_codecs", None) or DEFAULT_SKIP_CODECS))
    log.info("plan for %s: %s", path, plan)
    for idx, row in sub_rows.items():
        row.update(verdict=sub_langs.get(idx, "unknown"), heard=heard.get(idx, ""))
    if not (plan.no_english_audio or plan.needs_review):  # otherwise nothing is kept or removed
        for idx, row in audio_rows.items():
            row["keep"] = idx in plan.keep_audio
        for idx, row in sub_rows.items():
            row["keep"] = idx in plan.keep_subs
    found("audio", list(audio_rows.values()))
    found("subtitles", list(sub_rows.values()))

    if plan.no_english_audio:
        return Result("no_english", plan.reason, info.size)
    if plan.needs_review:
        return Result("review", plan.reason, info.size)
    if plan.nothing_to_do:
        return Result("skipped", plan.reason, info.size)

    new, out, note = _encode_and_verify(info, plan, s, report, found)
    if new is None:
        return Result(out, note, info.size)  # out holds the status here

    saved = 100 * (1 - new.size / info.size) if info.size else 0
    detail = (f"{summarize(info, plan)}{note}. "
              f"{info.size/1e9:.2f} GB -> {new.size/1e9:.2f} GB ({saved:.0f}% smaller)")
    if s.dry_run:
        out.unlink(missing_ok=True)
        return Result("done", "DRY RUN: " + detail, info.size, new.size, dry_run=True)

    report("replace", None, "swapping in the new file")
    try:
        _replace(info, out)
    except ReplaceError as e:
        out.unlink(missing_ok=True)
        return Result("skipped", f"not replaced: {e}", info.size)
    return Result("done", detail, info.size, new.size)


class ReplaceError(Exception):
    pass


def _replace(info, out: Path) -> None:
    """Swap the verified output in for the original, unless the original changed meanwhile."""
    src = Path(info.path)
    try:
        st = src.stat()
    except FileNotFoundError:
        raise ReplaceError("original was removed while processing")
    if st.st_size != info.size or (info.mtime and st.st_mtime != info.mtime):
        raise ReplaceError("original changed while processing (upgraded by Sonarr/Radarr?)")
    final = src.with_suffix(".mkv")
    if final != src and final.exists():
        raise ReplaceError(f"{final.name} already exists")
    os.replace(out, final)  # atomic: same folder, same filesystem
    if final != src:
        src.unlink(missing_ok=True)


def _encode_and_verify(info, plan, s: Settings, report: Report, found: Found = _noop):
    """Encode (or remux) and verify.

    Returns (new_info, out_path, note) on success, or (None, status, why) when nothing should be
    replaced. If a re-encode isn't worth it, falls back to only stripping tracks, keeping the
    original video untouched.
    """
    stage = "encode" if plan.reencode else "remux"
    v = info.video
    src = CODEC_NAMES.get(v.codec, v.codec.upper()) if v else "?"
    found("encode", {"mode": stage, "detail": f"{src} to HEVC 10-bit on the iGPU" if plan.reencode
                     else f"video copied ({src}), removing tracks only"})
    report(stage, 0.0, "starting")
    out = encode.run(info, plan, s.raw.get("video", {}),
                     on_progress=lambda pct, eta: report(stage, pct, f"ETA {eta}"))
    log.info("verifying output")
    report("verify", None, "decode check" if plan.reencode else "read check")
    try:
        new = verify(info, out, plan, s.raw.get("verify", {}))
        saved = 100 * (1 - new.size / info.size) if info.size else 0
        found("verify", {"ok": True, "size_after": new.size, "saved_pct": round(saved, 1)})
        return new, out, ""
    except TooLittleSaving as e:
        found("verify", {"ok": False, "detail": f"{e}; retrying as remux" if plan.drops_tracks else str(e)})
        out.unlink(missing_ok=True)
        if not plan.drops_tracks:
            return None, "skipped", f"kept original: {e}"
        log.info("%s; remuxing to strip tracks instead", e)
        plan.reencode = False
        new, out, note = _encode_and_verify(info, plan, s, report, found)
        return (new, out, f" ({e}, so the video was copied instead)") if new else (new, out, note)
    except VerifyError as e:
        found("verify", {"ok": False, "detail": str(e)[:300]})
        out.unlink(missing_ok=True)
        return None, "failed", f"verify: {e}"


CODEC_NAMES = {"h264": "H.264", "hevc": "HEVC", "mpeg2video": "MPEG-2", "mpeg4": "MPEG-4", "vc1": "VC-1",
               "av1": "AV1", "vp9": "VP9"}


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _langs(streams) -> str:
    tags = sorted({s.language for s in streams if s.language and s.language != "und"})
    return f" ({', '.join(tags)})" if tags else ""


def summarize(info, plan) -> str:
    """Human summary, e.g. 'Encoded H.264 to HEVC 10-bit; removed 2 audio tracks (fre, ger)
    and 4 subtitle tracks (spa, ...); kept 1 audio, 2 subtitles'."""
    parts = []
    v = info.video
    src = CODEC_NAMES.get(v.codec, v.codec.upper()) if v else "?"
    if plan.reencode:
        parts.append(f"Encoded {src} to HEVC")
    elif v and v.codec == "hevc":
        parts.append("Already HEVC, video copied")
    else:
        parts.append(f"Video copied ({src})")
    audio, subs = info.of("audio"), info.of("subtitle")
    gone_a = [s for s in audio if s.index not in plan.keep_audio]
    gone_s = [s for s in subs if s.index not in plan.keep_subs]
    removed = []
    if gone_a:
        removed.append(_plural(len(gone_a), "audio track") + _langs(gone_a))
    if gone_s:
        removed.append(_plural(len(gone_s), "subtitle track") + _langs(gone_s))
    parts.append("removed " + " and ".join(removed) if removed else "no tracks removed")
    parts.append(f"kept {len(plan.keep_audio)} audio, {_plural(len(plan.keep_subs), 'subtitle')}")
    return "; ".join(parts)


def _arr(s: Settings, source: str) -> Arr | None:
    if source == "sonarr" and s.sonarr_url:
        return Arr("sonarr", s.sonarr_url, s.sonarr_key)
    if source == "radarr" and s.radarr_url:
        return Arr("radarr", s.radarr_url, s.radarr_key)
    return None


def _tell_arr(arr: Arr, job, payload: dict, res: Result, s: Settings, report: Report) -> None:
    """Rescan after a replace. Errors here never undo what was already done."""
    if res.status != "done":
        return
    try:
        report("replace", None, f"asking {job['source'].title()} to rescan")
        arr.rescan(payload["item_id"])
    except Exception as e:  # noqa: BLE001
        log.exception("job %s: %s call failed", job["id"], job["source"])
        res.detail += f"; {job['source'].title()} rescan failed: {str(e)[:300]}"


# Jobs whose file was left in place but that the user may want gone.
DELETABLE = ("no_english", "review")


class DeleteRefused(Exception):
    """The file is not deleted; the message says why."""


def delete_by_hand(q: Queue, s: Settings, job_id: int) -> str:
    """Delete a rejected or needs-review file the user chose to get rid of, then tell Sonarr/Radarr.

    Goes through Sonarr/Radarr where it can (their recycle bin applies), blocklisting the grab first so
    the same release is not fetched again. Otherwise deletes the file itself and asks Sonarr/Radarr to
    rescan the series or movie, so they see it is missing. Returns what was done.
    """
    job = q.get(job_id)
    if not job:
        raise DeleteRefused("no such job")
    if job["status"] not in DELETABLE:
        raise DeleteRefused("only Rejected or Needs review files can be deleted here")
    if s.dry_run:
        raise DeleteRefused("DRY RUN is on, so nothing is deleted")
    path = Path(job["path"])
    if q.newer_job_for(job_id, job["path"]):
        raise DeleteRefused("this file was queued again after this check, so it may be a new copy; not deleted")
    if path.exists() and job["size_before"] and path.stat().st_size != job["size_before"]:
        raise DeleteRefused("the file has changed since it was checked (a new copy?), so it was not deleted")
    old = q.claim(job_id, DELETABLE, "deleting")
    if not old:
        raise DeleteRefused("this job changed meanwhile; refresh and try again")
    try:
        detail = _delete_and_tell_arr(s, job, path)
    except Exception as e:  # noqa: BLE001
        log.exception("job %s: delete by hand failed", job_id)
        q.set_status(job_id, old)  # put it back as it was, file may still be there
        raise DeleteRefused(f"delete failed: {str(e)[:300]}") from e
    q.set_status(job_id, "deleted", f"{job['detail']}; deleted by hand: {detail}")
    log.info("job %s deleted by hand: %s", job_id, detail)
    return detail


def _delete_and_tell_arr(s: Settings, job: dict, path: Path, search: bool = False) -> str:
    """Delete the file and tell Sonarr/Radarr. The same steps for the button and for automatic rejects:
    blocklist the grab if there is one, delete through Sonarr/Radarr (falling back to deleting the file
    here), rescan, and with `search` look for another copy, but only once the release is blocklisted,
    so the search can't fetch the same one again. Raises only if the file could not be removed."""
    payload = json.loads(job["payload"] or "{}")
    arr = _arr(s, job["source"])
    if not arr and job["source"] == "manual":  # queued by hand: find whose folder it is in
        for src in ("sonarr", "radarr"):
            a = _arr(s, src)
            try:
                item = a.find_item(str(path), s.map_path) if a else None
            except Exception as e:  # noqa: BLE001
                log.warning("%s lookup failed: %s", src, e)
                item = None
            if item is not None:
                arr, payload = a, {"item_id": item}
                break
    notes = []
    blocklisted = False
    if arr and payload.get("download_id"):
        try:
            blocklisted = arr.blocklist(payload["download_id"]) > 0
            notes.append("release blocklisted" if blocklisted else "no grab record to blocklist")
        except Exception as e:  # noqa: BLE001
            log.warning("job %s: blocklist failed: %s", job["id"], e)
            notes.append(f"couldn't blocklist ({str(e)[:100]})")
    if not path.exists():
        notes.insert(0, "file was already gone")
    else:
        via_arr = False
        if arr and payload.get("file_id"):
            try:
                arr.delete_file(payload["file_id"])
                via_arr = not path.exists()
            except Exception as e:  # noqa: BLE001  e.g. 404 when the file id changed; delete it ourselves
                log.warning("job %s: %s delete failed, deleting directly: %s", job["id"], arr.kind, e)
        if not via_arr:
            path.unlink(missing_ok=True)
        notes.insert(0, f"file deleted{f' by {arr.kind.title()}' if via_arr else ''}")
    if not arr:
        notes.append("no Sonarr/Radarr series or movie found for it, so nothing was told")
        return ", ".join(notes)
    try:
        arr.rescan(payload["item_id"])
        notes.append(f"{arr.kind.title()} asked to rescan")
    except Exception as e:  # noqa: BLE001  the file is gone either way
        notes.append(f"{arr.kind.title()} rescan failed: {str(e)[:200]}")
    if search and blocklisted:
        try:
            arr.search(payload["item_id"], payload.get("episode_ids"))
            notes.append("searched for another copy")
        except Exception as e:  # noqa: BLE001
            notes.append(f"search failed: {str(e)[:200]}")
    elif search and arr:
        notes.append(f"not searched, as the release isn't blocklisted; {arr.kind.title()} will pick up a new one")
    return ", ".join(notes)


def run_job(q: Queue, s: Settings, job: dict) -> Result:
    """Process one queued job, tell Sonarr/Radarr, and record the outcome."""
    payload = json.loads(job["payload"])
    report = lambda stage, progress=None, note="", _id=job["id"]: q.set_stage(_id, stage, progress, note)
    try:
        found = lambda step, value, _id=job["id"]: q.set_found(_id, step, value)
        res = process(job["path"], s, report, found)
    except Exception as e:  # noqa: BLE001
        log.exception("job %s failed", job["id"])
        res = Result("failed", str(e)[:1000])
    arr = _arr(s, job["source"])
    if res.status == "no_english":
        # Say plainly whether the file was really removed: "Rejected" alone doesn't tell you.
        action = s.get("no_english_audio", "action", "fail_and_research")
        if s.dry_run:
            res.dry_run = True
            res.detail += "; DRY RUN: file kept (live mode would delete it and tell Sonarr/Radarr)"
        elif action != "fail_and_research":
            res.detail += f"; file kept (no_english_audio.action is {action!r})"
        else:  # the same steps as the Delete file button
            report("replace", None, "deleting the file")
            try:
                res.detail += "; deleted automatically: " + _delete_and_tell_arr(s, job, Path(job["path"]), search=True)
                res.status = "deleted"
            except Exception as e:  # noqa: BLE001
                log.exception("job %s: automatic delete failed", job["id"])
                res.detail += f"; delete failed, file kept: {str(e)[:300]}"
    if arr and not s.dry_run:
        _tell_arr(arr, job, payload, res, s, report)
    log.info("job %s %s: %s", job["id"], res.status, res.detail)
    q.finish(job["id"], res.status, res.detail, res.size_before, res.size_after, res.dry_run)
    return res


def loop(q: Queue, s: Settings) -> None:
    while True:
        job = q.next()
        if not job:
            time.sleep(5)
            continue
        run_job(q, s, job)
