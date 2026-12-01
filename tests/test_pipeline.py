"""Unit tests plus a few real-ffmpeg checks of the CPU-side paths (no iGPU needed)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest

from d3converter import arr as arr_mod
from d3converter import encode, worker
from d3converter.jobs import Queue
from d3converter.language import ENGLISH, MAYBE, NOT_ENGLISH, UNKNOWN, detect_subtitles
from d3converter.plan import Plan, make_plan
from d3converter.probe import MediaInfo, Stream, probe
from d3converter.verify import _read_check

HAVE_FFMPEG = shutil.which("ffmpeg") is not None
needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg not installed")


def st(index, kind, codec="", lang="und", **raw):
    return Stream(index, kind, codec, lang, "", raw)


def info(*streams, size=1000, path="/x/a.mkv"):
    return MediaInfo(path, 3600.0, size, list(streams), {})


# ---------- plan: delete only on clear evidence ----------

def test_silent_untagged_audio_is_review_not_delete():
    i = info(st(0, "video", "h264"), st(1, "audio", "aac"))
    p = make_plan(i, {1: UNKNOWN}, {})
    assert p.needs_review and not p.no_english_audio


def test_borderline_is_review():
    i = info(st(0, "video", "h264"), st(1, "audio", "aac"), st(2, "audio", "aac"))
    p = make_plan(i, {1: MAYBE, 2: NOT_ENGLISH}, {})
    assert p.needs_review and "borderline" in p.reason


def test_all_clearly_foreign_is_no_english():
    i = info(st(0, "video", "h264"), st(1, "audio", "aac", "eng"), st(2, "audio", "aac"))
    p = make_plan(i, {1: NOT_ENGLISH, 2: NOT_ENGLISH}, {})
    assert p.no_english_audio and not p.needs_review


def test_unknown_but_tagged_english_kept():
    i = info(st(0, "video", "h264"), st(1, "audio", "aac", "eng"))
    p = make_plan(i, {1: UNKNOWN}, {})
    assert p.keep_audio == [1] and p.reencode


@pytest.mark.parametrize("codec", ["hevc", "av1"])
def test_efficient_codecs_not_reencoded(codec):
    i = info(st(0, "video", codec), st(1, "audio", "aac"), st(2, "audio", "aac"))
    p = make_plan(i, {1: ENGLISH, 2: NOT_ENGLISH}, {})
    assert not p.reencode and p.drops_tracks and not p.nothing_to_do


# ---------- encode command ----------

def test_full_gpu_path_chosen_for_progressive_h264():
    v = st(0, "video", "h264", pix_fmt="yuv420p", field_order="progressive")
    i = info(v, st(1, "audio", "aac"))
    plan = Plan(keep_audio=[1], reencode=True)
    assert encode.encode_paths(i, plan, {}) == ["qsv_full", "qsv", "vaapi"]
    cmd = encode.build_cmd(i, plan, Path("/x/.a.d3tmp"), {}, "qsv_full")
    assert cmd[cmd.index("-c:v") + 1] == "h264_qsv"            # GPU decoder before -i
    assert "vpp_qsv=format=p010" in cmd                        # 10-bit conversion on GPU
    assert "-look_ahead_depth" not in cmd


@pytest.mark.parametrize("raw", [dict(pix_fmt="yuv420p10le"), dict(pix_fmt="yuv420p", field_order="tt")])
def test_cpu_decode_when_gpu_cannot(raw):
    i = info(st(0, "video", "h264", **raw), st(1, "audio", "aac"))
    assert encode.encode_paths(i, Plan(keep_audio=[1], reencode=True), {}) == ["qsv", "vaapi"]


def test_temp_name_is_hidden_and_not_video():
    t = encode.temp_path("/tv/Show/S01E01.mkv")
    assert t.name == ".S01E01.d3tmp" and t.parent == Path("/tv/Show")


# ---------- replace safety ----------

def test_replace_refuses_if_original_changed(tmp_path):
    src = tmp_path / "a.mkv"
    src.write_bytes(b"x" * 10)
    i = info(size=10, path=str(src))
    i.mtime = src.stat().st_mtime
    out = tmp_path / ".a.d3tmp"
    out.write_bytes(b"y")
    src.write_bytes(b"z" * 11)  # Sonarr upgraded it meanwhile
    with pytest.raises(worker.ReplaceError):
        worker._replace(i, out)
    assert src.read_bytes() == b"z" * 11


def test_replace_mp4_to_mkv(tmp_path):
    src = tmp_path / "a.mp4"
    src.write_bytes(b"x" * 10)
    i = info(size=10, path=str(src))
    i.mtime = src.stat().st_mtime
    out = tmp_path / ".a.d3tmp"
    out.write_bytes(b"y")
    worker._replace(i, out)
    assert not src.exists() and (tmp_path / "a.mkv").read_bytes() == b"y"


# ---------- Sonarr / Radarr ----------

def _fake_arr(handler):
    a = arr_mod.Arr("sonarr", "http://sonarr", "k")
    a.client = httpx.Client(base_url="http://sonarr/api/v3", transport=httpx.MockTransport(handler))
    return a


def test_blocklist_sends_numeric_event_type():
    calls = []

    def handler(req):
        calls.append((req.method, req.url.path, dict(req.url.params)))
        if req.url.path.endswith("/history"):
            return httpx.Response(200, json={"records": [{"id": 7, "downloadId": "D", "eventType": "grabbed"}]})
        return httpx.Response(200, json={})

    assert _fake_arr(handler).blocklist("D") == 1
    assert calls[0][2]["eventType"] == "1"
    assert [c[:2] for c in calls[1:]] == [("POST", "/api/v3/history/failed/7")]


def test_rescan_error_keeps_done():
    def handler(req):
        return httpx.Response(500)

    res = worker.Result("done", "ok")
    worker._tell_arr(_fake_arr(handler), {"id": 1, "source": "sonarr"}, {"item_id": 1}, res,
                     worker.Settings(), lambda *a, **k: None)
    assert res.status == "done" and "rescan failed" in res.detail


# ---------- queue ----------

def test_crash_loop_is_capped(tmp_path):
    q = Queue(tmp_path)
    q.add("/a.mkv", "manual", {})
    for _ in range(3):
        assert q.next() is not None
        q = Queue(tmp_path, recover=True)  # container died mid-job
    assert q.next() is None
    assert q.recent()[0]["status"] == "failed"


# ---------- real ffmpeg: remux and subtitles ----------

ENGLISH_TEXT = ("Well, I suppose we should be going now. The train leaves at half past nine and "
                "I would rather not miss it again like we did last week. ")


def _srt(path: Path, text: str, n=40):
    path.write_text("".join(f"{i+1}\n00:00:{i:02d},000 --> 00:00:{i:02d},900\n{text}\n\n" for i in range(n)))


def _ff(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


@needs_ffmpeg
def test_mp4_mov_text_remuxes_to_mkv(tmp_path):
    eng = tmp_path / "e.srt"
    _srt(eng, ENGLISH_TEXT)
    src = tmp_path / "a.mp4"
    _ff("-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24:duration=40", "-f", "lavfi",
        "-i", "sine=duration=40", "-f", "lavfi", "-i", "sine=duration=40:frequency=300", "-i", str(eng),
        "-map", "0", "-map", "1", "-map", "2", "-map", "3", "-c:v", "libx264", "-c:a", "aac",
        "-c:s", "mov_text", "-metadata:s:s:0", "language=eng", str(src))
    i = probe(str(src))
    subs = i.of("subtitle")
    assert subs[0].codec == "mov_text"
    plan = Plan(keep_audio=[i.of("audio")[0].index], keep_subs=[subs[0].index])
    out = encode.run(i, plan, {})
    assert out.name == ".a.d3tmp"
    new = probe(str(out))
    assert new.of("subtitle")[0].codec == "subrip" and len(new.of("audio")) == 1
    assert _read_check(out) == ""
    assert new.already_processed


@needs_ffmpeg
def test_short_tagged_english_subs_kept_and_fonts_copied(tmp_path):
    eng, fr, forced = tmp_path / "e.srt", tmp_path / "f.srt", tmp_path / "x.srt"
    _srt(eng, ENGLISH_TEXT)
    _srt(fr, "Eh bien, je suppose que nous devrions partir maintenant. Le train part à neuf heures "
             "et demie et je préfère ne pas le rater encore une fois comme la semaine dernière. ")
    forced.write_text("1\n00:00:05,000 --> 00:00:06,000\nWhere is it?\n")
    font = tmp_path / "f.ttf"
    font.write_bytes(b"\0" * 64)
    src = tmp_path / "b.mkv"
    _ff("-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24:duration=40", "-f", "lavfi", "-i", "sine=duration=40",
        "-i", str(eng), "-i", str(fr), "-i", str(forced),
        "-map", "0", "-map", "1", "-map", "2", "-map", "3", "-map", "4", "-c:v", "libx264", "-c:a", "aac",
        "-c:s", "srt", "-metadata:s:s:0", "language=fre", "-metadata:s:s:1", "language=eng",
        "-metadata:s:s:2", "language=eng",
        "-attach", str(font), "-metadata:s:t", "mimetype=font/ttf", str(src))
    i = probe(str(src))
    langs = detect_subtitles(i)
    s = i.of("subtitle")
    # first track is English text mislabelled "fre"; second is French labelled "eng"; third is forced
    assert [langs[x.index] for x in s] == [ENGLISH, NOT_ENGLISH, ENGLISH]
    plan = make_plan(i, {i.of("audio")[0].index: ENGLISH}, langs)
    plan.reencode = False
    out = encode.run(i, plan, {})
    new = probe(str(out))
    assert len(new.of("attachment")) == 1 and len(new.of("subtitle")) == 2
    assert _read_check(out) == ""


def test_too_little_saving_falls_back_to_remux(tmp_path, monkeypatch):
    from d3converter.verify import TooLittleSaving
    runs = []

    def fake_run(i, plan, cfg, on_progress=None):
        runs.append(plan.reencode)
        out = tmp_path / ".a.d3tmp"
        out.write_bytes(b"y")
        return out

    def fake_verify(src, out, plan, cfg):
        if plan.reencode:
            raise TooLittleSaving("re-encode only 4% smaller")
        return info(size=900)

    monkeypatch.setattr(worker.encode, "run", fake_run)
    monkeypatch.setattr(worker, "verify", fake_verify)
    plan = Plan(keep_audio=[1], reencode=True, drops_tracks=True)
    new, out, note = worker._encode_and_verify(info(), plan, worker.Settings(), lambda *a, **k: None)
    assert runs == [True, False] and new.size == 900 and "copied instead" in note

    plan = Plan(keep_audio=[1], reencode=True, drops_tracks=False)
    new, status, note = worker._encode_and_verify(info(), plan, worker.Settings(), lambda *a, **k: None)
    assert new is None and status == "skipped" and note.startswith("kept original")


# ---------- queue controls ----------

def _paths(q):
    return [j["path"] for j in q.queued()]


def test_move_and_remove_only_touch_queued(tmp_path):
    q = Queue(tmp_path)
    for p in "abcd":
        q.add(f"/{p}.mkv", "manual", {})
    running = q.next()                       # /a.mkv starts
    ids = {j["path"]: j["id"] for j in q.queued()}
    assert _paths(q) == ["/b.mkv", "/c.mkv", "/d.mkv"]
    assert q.move(ids["/d.mkv"], "up") and _paths(q) == ["/b.mkv", "/d.mkv", "/c.mkv"]
    assert q.move(ids["/c.mkv"], "top") and _paths(q) == ["/c.mkv", "/b.mkv", "/d.mkv"]
    assert q.move(ids["/c.mkv"], "down") and _paths(q) == ["/b.mkv", "/c.mkv", "/d.mkv"]
    assert q.move(ids["/b.mkv"], "bottom") and _paths(q) == ["/c.mkv", "/d.mkv", "/b.mkv"]
    q.add("/e.mkv", "manual", {})            # new jobs still go to the back
    assert _paths(q)[-1] == "/e.mkv"
    assert q.next()["path"] == "/c.mkv"      # worker follows the new order
    assert not q.move(running["id"], "up") and not q.remove(running["id"])
    assert q.remove(ids["/d.mkv"]) and "/d.mkv" not in _paths(q)


def test_old_rows_without_pos_keep_id_order(tmp_path):
    q = Queue(tmp_path)
    q.add("/a.mkv", "manual", {})
    q.add("/b.mkv", "manual", {})
    q.db.execute("UPDATE jobs SET pos=NULL")  # as on a database from before this column
    q.db.commit()
    assert _paths(q) == ["/a.mkv", "/b.mkv"]
    q.add("/c.mkv", "manual", {})
    assert _paths(q) == ["/a.mkv", "/b.mkv", "/c.mkv"]


def test_queue_endpoints_need_token(tmp_path):
    from fastapi.testclient import TestClient
    from d3converter.api import create_app
    q = Queue(tmp_path)
    q.add("/a.mkv", "manual", {})
    q.add("/b.mkv", "manual", {})
    s = worker.Settings()
    s.webhook_token = "t"
    c = TestClient(create_app(q, s))
    b = q.queued()[1]["id"]
    assert c.post(f"/api/queue/{b}/move?to=up").status_code == 401
    assert c.delete(f"/api/queue/{b}").status_code == 401
    assert c.post(f"/api/queue/{b}/move?to=up&token=t").status_code == 200
    assert [j["path"] for j in c.get("/api/queue").json()] == ["/b.mkv", "/a.mkv"]
    assert c.post(f"/api/queue/{b}/move?to=sideways&token=t").status_code == 400
    assert c.delete(f"/api/queue/{b}?token=t").status_code == 200
    assert c.delete(f"/api/queue/{b}?token=t").status_code == 409


def test_findings_record_tracks_kept_and_removed(tmp_path, monkeypatch):
    i = info(st(0, "video", "h264", width=1920, height=1080, pix_fmt="yuv420p"),
             st(1, "audio", "ac3", "eng", channels=6), st(2, "audio", "aac", "eng"),
             st(3, "subtitle", "subrip", "eng"), st(4, "subtitle", "subrip", "spa"))
    monkeypatch.setattr(worker, "probe", lambda p: i)

    def fake_audio(info_, *a, on_track=None, on_result=None):
        on_result(1, ENGLISH, "en")
        on_result(2, NOT_ENGLISH, "es")      # tagged eng but really Spanish
        return {1: ENGLISH, 2: NOT_ENGLISH}

    def fake_subs(info_, keep, heard):
        heard.update({3: "English", 4: "Spanish"})
        return {3: ENGLISH, 4: NOT_ENGLISH}

    monkeypatch.setattr(worker.language, "detect_audio", fake_audio)
    monkeypatch.setattr(worker.language, "detect_subtitles", fake_subs)
    monkeypatch.setattr(worker, "_encode_and_verify", lambda *a: (None, "failed", "stop here"))
    q = Queue(tmp_path)
    q.add("/x/a.mkv", "manual", {})
    jid = q.next()["id"]
    worker.process("/x/a.mkv", worker.Settings(), found=lambda k, v: q.set_found(jid, k, v))
    f = q.recent()[0]["findings"]
    assert f["probe"]["codec"] == "H.264" and f["probe"]["audio"] == 2
    assert [(t["heard"], t["keep"]) for t in f["audio"]] == [("en", True), ("es", False)]
    assert [(t["heard"], t["keep"]) for t in f["subtitles"]] == [("English", True), ("Spanish", False)]
    assert f["audio"][0]["channels"] == 6


# ---------- end to end: a rejected file really gets deleted ----------

def _sonarr_download_payload(path: Path) -> dict:
    """Trimmed copy of the JSON Sonarr v4 posts on an "On Import" (Download) webhook."""
    return {"eventType": "Download", "isUpgrade": False, "downloadId": "ABC123",
            "series": {"id": 11, "title": "Show", "path": str(path.parent)},
            "episodes": [{"id": 101, "episodeNumber": 1, "seasonNumber": 1}],
            "episodeFile": {"id": 55, "relativePath": path.name, "path": str(path)}}


def _fake_sonarr(media: Path, calls: list):
    """A stand-in Sonarr that, like the real one, removes the file from disk on DELETE /episodefile."""
    def handler(req):
        calls.append((req.method, req.url.path))
        if req.url.path.endswith("/history"):
            return httpx.Response(200, json={"records": [
                {"id": 9, "downloadId": req.url.params["downloadId"], "eventType": "grabbed"}]})
        if req.method == "DELETE" and req.url.path == "/api/v3/episodefile/55":
            media.unlink()
        if req.url.path.endswith("/series"):
            return httpx.Response(200, json=[{"id": 11, "path": str(media.parent)}])
        if req.url.path.endswith("/command"):
            calls[-1] = (req.method, req.url.path, json.loads(req.content)["name"])
        return httpx.Response(200, json={})
    return _fake_arr(handler)


def _reject_run(tmp_path, monkeypatch, *, dry_run: bool, source: str = "sonarr", grab: bool = True):
    from fastapi.testclient import TestClient
    from d3converter.api import create_app
    media = tmp_path / "Show S01E01.mkv"
    media.write_bytes(b"video")
    q = Queue(tmp_path)
    s = worker.Settings(dry_run=dry_run, sonarr_url="http://sonarr", sonarr_key="k")
    if source == "sonarr":
        r = TestClient(create_app(q, s)).post("/webhook/sonarr", json=_sonarr_download_payload(media))
        assert r.json() == {"queued": True}
    else:
        q.add(str(media), "manual", {})
    calls: list = []
    fake = _fake_sonarr(media, calls)
    if not grab:
        fake.grab_records = lambda _id: []
    monkeypatch.setattr(worker, "_arr", lambda _s, src: fake if src == "sonarr" else None)
    monkeypatch.setattr(worker, "process", lambda path, *_a, **_k: worker.Result(
        "no_english", "no English audio detected", Path(path).stat().st_size))
    res = worker.run_job(q, s, q.next())
    return media, calls, res, q.recent(1)[0]


def test_live_reject_deletes_blocklists_and_researches(tmp_path, monkeypatch):
    media, calls, res, row = _reject_run(tmp_path, monkeypatch, dry_run=False)
    assert not media.exists()
    assert calls == [("GET", "/api/v3/history"), ("POST", "/api/v3/history/failed/9"),
                     ("DELETE", "/api/v3/episodefile/55"), ("POST", "/api/v3/command", "RescanSeries"),
                     ("POST", "/api/v3/command", "EpisodeSearch")]
    assert row["status"] == "deleted"
    assert "deleted automatically: file deleted by Sonarr, release blocklisted" in row["detail"]
    assert "searched for another copy" in row["detail"]


def test_dry_run_reject_keeps_file_and_says_so(tmp_path, monkeypatch):
    media, calls, res, row = _reject_run(tmp_path, monkeypatch, dry_run=True)
    assert media.exists() and calls == []
    assert "DRY RUN: file kept" in row["detail"] and row["status"] == "no_english"


def test_manual_reject_is_deleted_and_series_rescanned(tmp_path, monkeypatch):
    media, calls, res, row = _reject_run(tmp_path, monkeypatch, dry_run=False, source="manual")
    assert not media.exists()
    assert calls == [("GET", "/api/v3/series"), ("POST", "/api/v3/command", "RescanSeries")]
    assert row["status"] == "deleted" and "Sonarr asked to rescan" in row["detail"]


def test_reject_without_grab_record_is_deleted_but_not_searched(tmp_path, monkeypatch):
    media, calls, res, row = _reject_run(tmp_path, monkeypatch, dry_run=False, grab=False)
    assert not media.exists() and ("POST", "/api/v3/command", "EpisodeSearch") not in calls
    assert ("POST", "/api/v3/command", "RescanSeries") in calls
    assert row["status"] == "deleted" and "not searched" in row["detail"]


def test_reject_falls_back_to_deleting_itself(tmp_path, monkeypatch):
    def handler(req):
        if req.method == "DELETE":
            return httpx.Response(404)
        return httpx.Response(200, json={"records": []})
    fake = _fake_arr(handler)
    media = tmp_path / "Show S01E01.mkv"
    media.write_bytes(b"video")
    q = Queue(tmp_path)
    q.add(str(media), "sonarr", {"item_id": 11, "file_id": 55, "episode_ids": [101], "download_id": "X"})
    monkeypatch.setattr(worker, "_arr", lambda _s, src: fake)
    monkeypatch.setattr(worker, "process", lambda path, *_a, **_k: worker.Result("no_english", "no English", 5))
    worker.run_job(q, worker.Settings(dry_run=False), q.next())
    assert not media.exists() and q.recent(1)[0]["status"] == "deleted"


# ---------- deleting a rejected file by hand ----------

def _rejected_job(tmp_path, *, source="sonarr", status="no_english", payload=None):
    media = tmp_path / "Show S01E01.mkv"
    media.write_bytes(b"video")
    q = Queue(tmp_path)
    q.add(str(media), source, payload if payload is not None else
          {"item_id": 11, "file_id": 55, "episode_ids": [101], "download_id": "ABC123"})
    jid = q.next()["id"]
    q.finish(jid, status, "no English audio detected; file kept", media.stat().st_size)
    return media, q, jid


def _client(q, s):
    from fastapi.testclient import TestClient
    from d3converter.api import create_app
    return TestClient(create_app(q, s))


def test_delete_by_hand_goes_through_sonarr_then_rescans(tmp_path, monkeypatch):
    media, q, jid = _rejected_job(tmp_path, status="review")
    calls: list = []
    fake = _fake_sonarr(media, calls)
    monkeypatch.setattr(worker, "_arr", lambda _s, src: fake if src == "sonarr" else None)
    s = worker.Settings(dry_run=False, webhook_token="t")
    c = _client(q, s)
    assert c.post(f"/api/jobs/{jid}/delete").status_code == 401
    r = c.post(f"/api/jobs/{jid}/delete?token=t")
    assert r.status_code == 200, r.text
    assert not media.exists()
    assert calls == [("GET", "/api/v3/history"), ("POST", "/api/v3/history/failed/9"),
                     ("DELETE", "/api/v3/episodefile/55"), ("POST", "/api/v3/command", "RescanSeries")]
    row = q.get(jid)
    assert row["status"] == "deleted" and "deleted by hand: file deleted by Sonarr" in row["detail"]
    assert "asked to rescan" in row["detail"]
    assert c.post(f"/api/jobs/{jid}/delete?token=t").status_code == 409   # only once


def test_delete_by_hand_falls_back_to_disk_when_sonarr_delete_fails(tmp_path, monkeypatch):
    media, q, jid = _rejected_job(tmp_path)
    calls = []

    def handler(req):
        calls.append((req.method, req.url.path))
        if req.method == "DELETE":
            return httpx.Response(404)
        return httpx.Response(200, json={"records": []})
    fake = _fake_arr(handler)
    monkeypatch.setattr(worker, "_arr", lambda _s, src: fake if src == "sonarr" else None)
    detail = worker.delete_by_hand(q, worker.Settings(dry_run=False), jid)
    assert not media.exists() and ("POST", "/api/v3/command") in calls
    assert detail.startswith("file deleted,") and "Sonarr asked to rescan" in detail


def test_delete_by_hand_manual_job_finds_series_by_folder(tmp_path, monkeypatch):
    media, q, jid = _rejected_job(tmp_path, source="manual", payload={})
    sent = []

    def handler(req):
        if req.url.path.endswith("/series"):
            return httpx.Response(200, json=[{"id": 3, "path": "/elsewhere"}, {"id": 11, "path": str(tmp_path)}])
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={})
    fake = _fake_arr(handler)
    monkeypatch.setattr(worker, "_arr", lambda _s, src: fake if src == "sonarr" else None)
    worker.delete_by_hand(q, worker.Settings(dry_run=False), jid)
    assert not media.exists() and sent == [{"name": "RescanSeries", "seriesId": 11}]


def test_delete_by_hand_refusals_leave_file(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "_arr", lambda *_: None)
    media, q, jid = _rejected_job(tmp_path)
    with pytest.raises(worker.DeleteRefused, match="DRY RUN"):
        worker.delete_by_hand(q, worker.Settings(dry_run=True), jid)
    media.write_bytes(b"a newer, bigger copy")           # Sonarr imported a new file at the same path
    with pytest.raises(worker.DeleteRefused, match="changed"):
        worker.delete_by_hand(q, worker.Settings(dry_run=False), jid)
    q.add(str(media), "sonarr", {})                        # and queued it again
    with pytest.raises(worker.DeleteRefused, match="queued again"):
        worker.delete_by_hand(q, worker.Settings(dry_run=False), jid)
    assert media.exists() and q.get(jid)["status"] == "no_english"
    q.finish(q.next()["id"], "done", "ok")
    with pytest.raises(worker.DeleteRefused, match="only Rejected"):
        worker.delete_by_hand(q, worker.Settings(dry_run=False), jid + 1)
