# D3 Converter: plan

## Requirements (from Lee, 2026-11-29)

| Topic | Decision |
|---|---|
| Hardware | Intel 11th gen i5 iGPU (Gen12 / Xe). Supports HEVC 8 and 10-bit encode via QSV/VAAPI. |
| Host | Docker Compose inside a Proxmox LXC. `/dev/dri` passthrough still to do (see LXC_SETUP.md). |
| Media | TV at `/mnt/user/TVShows` (LXC mount point). Movies at `/mnt/user/Movies`. |
| Trigger | Sonarr/Radarr webhooks (On Import, On Upgrade). |
| After replace | Tell Sonarr/Radarr to rescan the series/movie. |
| No English audio | Delete file, mark release failed (blocklist), trigger a new search. |
| Subtitles | Keep English only. Detect language from the text, not the tag. |
| Already HEVC | Don't re-encode. Only strip non-English audio/subs (remux). |
| Video quality | Visually the same as source. |
| Audio | Copy untouched. |
| Language | Python 3.12. |

## Architecture

One container, one process:

```
Sonarr/Radarr ──webhook──▶ FastAPI receiver ──▶ SQLite job queue ──▶ single worker
                                                                     │
                     probe → detect languages → plan → ffmpeg (QSV) → verify → replace → rescan
```

- **Receiver** (`api.py`): accepts the webhook, maps the *arr path to the container path,
  and queues a job. Returns immediately.
- **Queue** (`jobs.py`): SQLite table of jobs with status, so restarts don't lose work and
  the same file is never processed twice.
- **Worker** (`worker.py`): one job at a time. The iGPU handles one 4K or two 1080p encodes
  well; one at a time keeps it simple and predictable. Configurable later.
- **Status**: `GET /jobs` returns recent jobs as JSON. A small web page can come later.

## Pipeline detail

### 1. Probe
`ffprobe -show_streams -show_format -of json`. Record video codec, bit depth, HDR metadata,
audio and subtitle streams with their tags.

### 2. Audio language detection
For each audio track, extract three 30 second mono 16 kHz clips (at about 10%, 40% and 70%
of the runtime, avoiding intros and credits) and run
[faster-whisper](https://github.com/SYSTRAN/faster-whisper) language detection (`small` model,
CPU, int8). A track counts as English if the average English probability is ≥ 0.6
(configurable). Clips with little speech are ignored using Whisper's built-in VAD.

Cost: a few seconds per track on CPU. The model (~500 MB) is cached in a volume.

Result per track: `english`, `not_english`, or `unknown` (no speech found).
- Keep every `english` track.
- If no track is `english` but some are `unknown` and tagged `eng`, keep those (trust the tag
  when we can't hear speech, e.g. music-only clips).
- If nothing qualifies → **no English audio** path (below).

### 3. Subtitle language detection
- **Text subs** (SRT, ASS, mov_text, WebVTT): extract to text, run
  [lingua](https://github.com/pemistahl/lingua-py) on the dialogue. Keep if English.
- **Image subs** (PGS, VobSub): can't read without OCR. Phase 1: keep if tagged `eng`,
  drop otherwise. Phase 2 (optional): OCR a sample of frames with Tesseract to confirm.
- Forced/SDH English tracks are both kept.

### 4. Encode plan
- Video not HEVC → `hevc_qsv`, `-preset slow`, ICQ `-global_quality 22` (tunable),
  output **10-bit (main10)** even for 8-bit sources (better quality per bit, no banding).
  HDR10 metadata is passed through. Dolby Vision files: skip re-encode, remux only (QSV can't
  keep DV reliably).
- Video already HEVC → `-c:v copy`.
- Audio → `-c:a copy` on kept tracks. Subs → `-c:s copy` on kept tracks.
- Chapters and global metadata kept. Container: MKV. Output written to a temp file in the
  same folder (hidden `.<name>.d3tmp`, which Plex and Sonarr/Radarr ignore) so the final move is an atomic rename on the same filesystem.
- Fallback: if QSV fails to initialise, try `hevc_vaapi`; if that fails, the job fails
  (no slow CPU encoding by default).

### 5. Verify
All must pass, else the temp file is deleted and the original is kept:
- Output size < input size (only required when we re-encoded; a remux just needs to not
  be larger than input + 1%).
- Duration within 2 seconds of the source.
- Expected stream counts (1 video, N kept audio, M kept subs).
- Full decode with no errors: `ffmpeg -v error -hwaccel qsv -i out.mkv -f null -`.
- Optional (later): VMAF on a few 10 second samples, fail below a threshold.

### 6. Replace
- Atomic rename of temp over the original (or to `<name>.mkv` if the original was `.mp4`/`.avi`,
  then delete the original).
- Write a `D3_PROCESSED=1` MKV tag so re-imports are skipped.
- `DRY_RUN=true` stops before this step.

### 7. Notify Sonarr/Radarr
- Sonarr: `POST /api/v3/command {"name":"RescanSeries","seriesId":N}`
- Radarr: `POST /api/v3/command {"name":"RescanMovie","movieId":N}`
- A rescan doesn't fire another On Import, so there's no loop.

### No English audio path
1. Look up the grab in history (`GET /api/v3/history?eventType=grabbed&...` matched on
   `downloadId` from the webhook).
2. `POST /api/v3/history/failed/{id}` — blocklists the release.
3. Delete the episode/movie file through the *arr API (`DELETE /api/v3/episodefile/{id}` or
   `/moviefile/{id}`) so the library stays consistent.
4. Trigger a search: `EpisodeSearch` / `MoviesSearch`.
5. Log it clearly. With `DRY_RUN=true` only the log happens.

## Safety

- Dry run by default until Lee is happy.
- Never touch the original until verification passes.
- One job per file path, deduplicated in SQLite.
- A stale temp file from a crashed run is overwritten when that file is retried.
- Optional "keep originals for N days" folder (off by default).

## Milestones

1. **Scaffold** (this commit): compose, Dockerfile, config, module skeleton, docs.
2. **Core pipeline**: probe, plan, encode, verify, replace in dry run. Test on a few files by
   hand with `d3converter process <file>`.
3. **Language detection**: Whisper audio detection, lingua subtitle detection.
4. **Webhooks + *arr API**: receiver, rescan, no-English failure path.
5. **Hardening**: retries, temp cleanup, status endpoint, tests.
6. **Optional**: image subtitle OCR, VMAF check, small web UI, backlog scan of the existing
   library.

## Open questions
- Do Sonarr/Radarr run in the same LXC/Docker network, or elsewhere? (Affects URLs and
  path mapping.)
- Should the existing library be processed too (backlog scan), or only new imports?
