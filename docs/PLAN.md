# D3 Converter: design

## Requirements (from Lee, 2026-11-29)

| Topic | Decision |
|---|---|
| Hardware | Intel iGPU, Coffee Lake (Gen9, UHD 630 class). HEVC 8 and 10-bit encode and decode via QSV. |
| Host | Proxmox LXC `d3converter` with `/dev/dri/renderD128` passed through, Docker inside, deployed as a Komodo stack (see KOMODO.md). |
| Media | TV at `/mnt/user/TVShows`, movies at `/mnt/user/Movies` (LXC mount points, same paths in the container). |
| Trigger | Sonarr/Radarr webhooks (On Import, On Upgrade). Files can also be queued by hand in the web UI. |
| After replace | Tell Sonarr/Radarr to rescan the series/movie. |
| No English audio | Delete file, mark release failed (blocklist), trigger a new search. Only when certain (see below). |
| Subtitles | Keep English only. Detect language from the text, not the tag. |
| Already HEVC | Don't re-encode. Only strip non-English audio/subs (remux). Same for AV1. |
| Video quality | Visually the same as source. |
| Audio | Copy untouched. |
| Language | Python 3.12. |

## Architecture

One container, one process:

```
Sonarr/Radarr ──webhook──▶ FastAPI receiver ──▶ SQLite job queue ──▶ single worker
Web UI (:8585) ──queue──▶                                            │
       probe → audio language → subtitle language → encode/remux (QSV) → verify → replace → rescan
```

- **Receiver** (`api.py`): accepts the webhook (only `Download` events, which covers imports and
  upgrades), maps the *arr path to the container path, and queues a job. Returns immediately.
  Optional `WEBHOOK_TOKEN` is checked as `?token=`.
- **Queue** (`jobs.py`): SQLite table of jobs with status and live step/progress, so restarts don't
  lose work and the same file is never queued twice. A job interrupted by a crash or restart is
  retried, up to 3 attempts. Queued jobs run in `pos` order (new jobs go to the back) and can be
  reordered or removed; running and finished jobs can't. Each job also stores `findings`: JSON
  of what each step found (video details; every audio/subtitle track with its tag, detected
  language and whether it is kept), which the UI draws under the step bar.
- **Worker** (`worker.py`): one job at a time, reporting its step (1 to 6) and progress to the queue.
- **Web UI** (`static/index.html`, served at `/`): stats, current job with step, ETA and per-step
  findings (tracks coloured kept/removed), the queue with move/remove buttons, manual queue box,
  history. JSON at `/api/jobs`, `/api/queue` and `/api/stats`; `/health` for the container
  healthcheck. Endpoints that change the queue (`POST /api/queue`, `POST /api/queue/<id>/move`,
  `DELETE /api/queue/<id>`) check `WEBHOOK_TOKEN` like the webhooks do; the page passes on the
  `?token=` it was opened with.

Job statuses: `queued`, `running`, `done` (Converted), `skipped`, `review` (Needs review: unsure,
file untouched), `no_english` (Rejected, kept in DRY RUN), `deleted`, `failed`.

## Pipeline

### 1. Probe
`ffprobe -show_streams -show_format -of json`. Records video codec, pixel format, field order,
HDR / Dolby Vision, audio and subtitle streams with their tags. Files already carrying the
`D3_PROCESSED=1` tag are skipped.

### 2. Audio language detection
For each audio track, decode three 30 second mono 16 kHz clips (at 10%, 40% and 70% of the
runtime) and run [faster-whisper](https://github.com/SYSTRAN/faster-whisper) language detection
(`small` model, CPU, int8, built-in VAD). Clips with under 3 seconds of speech are ignored.

Result per track:
- `english`: average English probability ≥ 0.6 (configurable).
- `maybe_english`: average below the threshold but at least one clip sounded English.
- `not_english`: every scored clip was clearly another language.
- `unknown`: no speech found.

Keep every `english` track. If none, keep `unknown` tracks tagged `eng` (music-only clips).
If still none:
- every track `not_english` → **no English audio** path (below);
- otherwise → status **review**, file left untouched.

The model (~500 MB) is cached under `/data/models`.

### 3. Subtitle language detection
- **Text subs** (SRT, ASS, mov_text, WebVTT): the first 30 minutes of every text track are
  extracted in one ffmpeg pass and checked with [lingua](https://github.com/pemistahl/lingua-py).
  Tracks with too little text to judge (typically forced subs) fall back to the tag.
- **Image subs** (PGS, VobSub): kept if tagged `eng` (untagged too, if
  `keep_untagged_image_subs` is on). No OCR yet.

### 4. Encode plan
- Video codec in `skip_codecs` (default `hevc`, `av1`), or Dolby Vision → video copied (remux).
  If nothing would be removed either, the job is skipped.
- Otherwise → `hevc_qsv`, `-preset slow`, ICQ `-global_quality 22`, 10-bit `main10` output.
- Encode paths, tried in order until one works:
  1. **Full GPU** (`qsv_full`): QSV decode, `vpp_qsv` 10-bit conversion, QSV encode. Used when the
     iGPU can decode the source (H.264, HEVC, MPEG-2, VC-1, VP9; progressive 8-bit, or 10-bit for
     HEVC/VP9).
  2. **CPU decode** (`qsv`): software decode, upload, QSV encode. Covers interlaced or otherwise
     unsupported sources.
  3. **VAAPI** (`hevc_vaapi`): last resort.
- Audio, subs and attachments copied. `mov_text` subs converted to SRT for MKV. Chapters and
  metadata kept. Output is MKV, tagged `D3_PROCESSED=1`.
- Written to a hidden temp file next to the source (`.<name>.d3tmp`), which Plex and
  Sonarr/Radarr ignore, so the final move is an atomic rename on the same filesystem.

### 5. Verify
All must pass, else the temp file is deleted and the original kept:
- Re-encode: at least `min_saving` (default 10%) smaller. If not, and tracks are being removed,
  the job falls back to a remux (video copied, tracks stripped); otherwise it is skipped.
- Remux: not more than 1% larger than the source.
- Duration within 2 seconds of the source.
- Audio and subtitle counts match the plan; video present (and HEVC for a re-encode).
- Re-encode: full video decode, on the iGPU first then CPU, with no errors. Remux: every
  packet read back without decoding.

### 6. Replace
- Re-check the original hasn't changed or vanished since probing (e.g. upgraded mid-encode).
- Atomic rename of the temp file to `<name>.mkv`; if the original was `.mp4`/`.avi` etc. it is then
  deleted. Refuses if a different `<name>.mkv` already exists.
- `DRY_RUN=true` stops before this step.

### 7. Notify Sonarr/Radarr
- Sonarr: `POST /api/v3/command {"name":"RescanSeries","seriesId":N}`
- Radarr: `POST /api/v3/command {"name":"RescanMovie","movieId":N}`
- A rescan doesn't fire another On Import, so there's no loop.

### No English audio path
Only when every track was clearly heard as another language, and `no_english_audio.action`
is `fail_and_research`:
1. Find the grab in history (`GET /api/v3/history?downloadId=…&eventType=1`).
2. If there is no grab record, stop: status **review**, file kept (a re-search could fetch the
   same release again).
3. `POST /api/v3/history/failed/{id}` to blocklist the release.
4. Delete the file through the *arr API (`DELETE /api/v3/episodefile/{id}` or `/moviefile/{id}`).
5. Search again: `EpisodeSearch` / `MoviesSearch`.

Any failure in these calls marks the job **review** rather than retrying.

## Safety

- Never touch the original until verification passes and it is unchanged since probing.
- Deleting only on a clear "not English" verdict with a blocklisted release.
- One active job per file path, deduplicated in SQLite.
- A stale temp file from a crashed run is overwritten when that file is retried.
- `DRY_RUN=true` for testing changes (the live deployment runs with it off).

## Status (2026-11-29)

Done: core pipeline, language detection, webhooks and *arr API, web UI with step progress,
GHCR image and Komodo deployment, full-GPU encode with CPU-decode fallback, GPU verify.
Running live on the `d3converter` LXC.

Possible later work: image subtitle OCR, VMAF spot checks, a backlog scan of the existing library.
