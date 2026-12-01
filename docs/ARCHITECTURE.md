# Architecture

## Deployment

```mermaid
flowchart LR
  subgraph GH[GitHub]
    repo[leeholroyd/d3-converter] -- push to main --> act[Actions: Docker image]
    act -- image + SBOM + provenance --> ghcr[(ghcr.io/leeholroyd/d3-converter)]
  end

  subgraph PVE[Proxmox host]
    gpu[[Intel iGPU<br/>Coffee Lake Gen9]]
    subgraph LXC[LXC d3converter]
      peri[Komodo Periphery] -- deploy stack --> d3
      subgraph d3[container d3converter]
        api[FastAPI :8585<br/>webhooks + web UI]
        q[(SQLite jobs.db<br/>/data)]
        w[Worker]
        api --> q --> w
      end
    end
    media[(/mnt/user/TVShows<br/>/mnt/user/Movies)]
  end

  komodo[Komodo Core] --> peri
  ghcr -- pull --> d3
  gpu -- /dev/dri/renderD128 --> w
  media <-- read / replace --> w
  sonarr[Sonarr] & radarr[Radarr] -- webhook On Import / Upgrade --> api
  w -- rescan / blocklist + delete + search --> sonarr & radarr
  browser[Browser] --> api
```

## One file through the pipeline

```mermaid
flowchart TD
  A[Webhook or manual queue] --> P[1 Probe<br/>ffprobe]
  P -->|D3_PROCESSED tag| SKIP[Skipped]
  P --> AU[2 Audio language<br/>Whisper on 3 clips per track]
  AU --> SU[3 Subtitle language<br/>lingua on text, tag for image subs]
  SU --> PL{Plan}
  PL -->|every track clearly not English| NE[Deleted:<br/>blocklist, delete, rescan, re-search]
  PL -->|borderline or silent| RV[Needs review<br/>file untouched]
  PL -->|HEVC/AV1, only English tracks| SKIP
  PL -->|HEVC/AV1/Dolby Vision| RM[4 Remux<br/>video copied, tracks stripped]
  PL -->|other codecs| EN[4 Encode HEVC 10-bit<br/>full GPU → CPU decode → VAAPI]
  EN --> V[5 Verify<br/>size, duration, tracks, GPU decode]
  RM --> V
  V -->|under min_saving and tracks to drop| RM
  V -->|fails| F[Failed<br/>original kept]
  V --> R[6 Replace<br/>atomic rename if original unchanged]
  R --> RS[Rescan in Sonarr/Radarr] --> D[Converted]
```

## Reasoning

**A fixed pipeline instead of Tdarr.** The rules are few and firm (English audio and subs only,
HEVC, audio untouched), so a single Python process with one hard-coded flow is easier to trust
and debug than a plugin/flow engine with a separate server and nodes.

**Webhooks, not folder watching.** Sonarr/Radarr know exactly when an import has finished and
which series/movie and release it belongs to. That gives a complete file (no half-copied
downloads) and the ids needed to rescan, blocklist and re-search.

**Detect language by content.** Release tags are often wrong or `und`. Whisper's language
detection on three short clips (10%, 40%, 70%, avoiding intros and credits) is cheap on CPU
and reliable; lingua does the same for subtitle text. Image subtitles can't be read without OCR,
so their tag is trusted for now.

**Delete only when certain.** Deleting is the one irreversible action. It needs every audio track
heard as another language. The release is blocklisted when there is a grab record, and only then is
a search started, so it can't fetch the same release in a loop. Without one (hand-queued files,
manual imports) the file is still deleted and the series or movie rescanned, and Sonarr/Radarr
re-grab in their own time. Everything uncertain becomes **Needs review** and the file is left alone
until you press **Delete file…**.

**Full-GPU encode with fallbacks.** On the Gen9 iGPU, decoding, 10-bit conversion (`vpp_qsv`) and
HEVC encoding all on the GPU avoids copying every frame through the CPU, which was the
bottleneck. Sources the GPU can't decode (interlaced, unusual pixel formats) fall back to CPU
decode + QSV encode, then VAAPI, so a file is never failed only because of the fast path.

**10-bit HEVC at ICQ 22.** 10-bit gives better quality per bit and no banding, even from 8-bit
sources. ICQ (constant quality) targets "visually the same" rather than a bitrate.

**Don't re-encode efficient codecs.** HEVC and AV1 (`skip_codecs`) are already efficient, and
re-encoding them costs quality for little gain; those files only have tracks stripped. Dolby
Vision is remuxed because QSV can't keep it reliably.

**`min_saving` guard.** Every re-encode loses a little quality. If it saves under 10%, it isn't
worth it, so the original video is kept (and only tracks are stripped if there are any to drop).

**Verify before replace, replace atomically.** The output must match the planned tracks, duration
and decode cleanly (on the GPU, falling back to CPU). It's written as a hidden `.d3tmp` file in
the same folder so Plex and the *arr apps ignore it, and the swap is a single rename. The
original is re-checked first, so a file Sonarr/Radarr upgraded mid-encode isn't overwritten.

**One worker, SQLite queue.** One encode at a time keeps the iGPU and CPU predictable. SQLite
survives restarts, prevents queueing the same file twice, and caps retries of a job that keeps
crashing the container. Order is a `pos` column rather than the id, so queued jobs can be
reordered from the UI; moves and deletes only ever match `status='queued'`, so the job the worker
has already picked up can't be pulled out from under it.

**Findings stored per job.** Each step writes what it found (tracks, detected language, keep or
remove) to the job's `findings` JSON as it goes, so the UI shows decisions live and keeps them in
the history, without parsing logs.

**Prebuilt image + Komodo.** GitHub Actions builds the image (with SBOM and provenance) on every
merge; Komodo pulls it, so the LXC needs no source checkout or build tools, and a branch can be
tested by setting `D3_TAG=sha-<commit>`.

**Container drops root.** It starts as root only to fix `/data` ownership and join whatever groups
own `/dev/dri`, then runs as `PUID:PGID`, so replaced files keep the media owner and no
`RENDER_GID` has to be looked up by hand.
