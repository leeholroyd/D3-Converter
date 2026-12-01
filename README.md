# D3 Converter

A small, opinionated media processor for Sonarr and Radarr imports. It is a lightweight
alternative to Tdarr: no flows or plugins, just one fixed pipeline, run on an Intel iGPU.

For every file Sonarr/Radarr imports it will:

1. **Probe** the file (codecs, streams, language tags).
2. **Audio:** listen to each audio track with Whisper and detect its real language (tags are often wrong).
3. **Subtitles:** read each text subtitle track and detect its real language.
4. **Encode:** keep only English audio and English subtitles, and re-encode the video to HEVC 10-bit
   on the iGPU (Quick Sync). Video that is already HEVC or AV1 is copied, only the extra tracks are
   stripped. Audio is always copied untouched.
5. **Verify:** the new file must be the same length, have the planned tracks, decode cleanly, and
   (for a re-encode) be at least 10% smaller. If a re-encode saves too little, the original video is
   kept and only the tracks are stripped.
6. **Replace** the original and tell Sonarr/Radarr to rescan.

If every audio track is clearly heard as another language, the file is deleted automatically, the
same way as the **Delete file…** button: the release is blocklisted if there is a grab record, the
file is deleted through Sonarr/Radarr (or by D3 if that fails, or for files queued by hand) and the
series or movie is rescanned. Sonarr/Radarr are asked to search for another copy only when the
release was blocklisted, so they can't fetch the same one again; otherwise they pick up a new one
as usual. The job then shows **Deleted**. If it's borderline (some English heard, or too little
speech to judge), the file is left alone and the job is marked **Needs review**.

- Deploying with Komodo: [docs/KOMODO.md](docs/KOMODO.md)
- Proxmox LXC + iGPU setup: [docs/LXC_SETUP.md](docs/LXC_SETUP.md)
- Architecture diagram and reasoning: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- Pipeline details and decisions: [docs/PLAN.md](docs/PLAN.md)

## Deploy

The image is built by GitHub Actions on every push to `main` and published to
`ghcr.io/leeholroyd/d3-converter:latest`, with an SBOM and build provenance attached (see
[docs/KOMODO.md](docs/KOMODO.md#sbom)). The normal way to run it is a **Komodo stack**
pulling that image: see [docs/KOMODO.md](docs/KOMODO.md).

Without Komodo, the same compose file works on its own:

```bash
cp .env.example .env              # add Sonarr/Radarr URLs and API keys
docker compose pull && docker compose up -d
```

To build from source instead of pulling (secondary route, e.g. for testing local changes):
`docker compose -f docker-compose.yml -f compose.build.yml up -d --build`.

`config/config.yml` is optional. Copy `config/config.example.yml` to tune quality, the minimum
saving, which codecs are never re-encoded, or path mappings.

Check the GPU from inside the container:

```bash
docker exec d3converter d3converter selftest   # all four checks should say OK
```

## Sonarr and Radarr webhooks

In each app: Settings → Connect → + → Webhook.

- URL: `http://<lxc-ip>:8585/webhook/sonarr` (or `/webhook/radarr`). If `WEBHOOK_TOKEN` is set,
  add `?token=<value>`.
- Method: POST
- Triggers: On Import (On File Import) and On Upgrade

TV (`/mnt/user/TVShows`) and movies (`/mnt/user/Movies`) are both mounted at the same paths
inside the container. If Sonarr/Radarr see different paths, add `path_mappings` in `config.yml`.

## Web UI

Open `http://<lxc-ip>:8585/` for a dashboard:

- Space saved, and counts of Converted, Skipped, Needs review, Rejected (no English audio) and
  Failed.
- **Now processing**: the file, a six-step bar (e.g. "Step 4/6 · Encoding"), progress and ETA.
  Under each step is what it found: video codec, resolution and size; how many audio and subtitle
  tracks were kept and removed; how it is being encoded; and the size after verifying. Below the
  bar every audio and subtitle track is listed with the language it was detected as: **green** is
  English and kept, **red** (struck through) is another language and will be removed, amber is
  unsure, and a dashed grey chip is still being checked. Each chip also shows the codec, channels
  and the language the file *claimed* (e.g. "tagged eng"), so mislabelled tracks stand out.
- **Up next**: the queued files in the order they will run. Each has buttons to move it to the
  top (⤒), up (↑), down (↓), or remove it (✕, click twice to confirm). Only queued files can be
  moved or removed; the file being processed can't be.
- A box to queue a file by path.
- A filterable history saying what was done to each file, with a **Tracks** link that shows the
  same track chips for finished jobs.
- **Delete file…** on Rejected and Needs review rows (live mode only): deletes a file D3 left in
  place. Click it, then **Yes, delete it** to confirm. Where the job came from a Sonarr/Radarr
  webhook, D3 blocklists that release and deletes through Sonarr/Radarr (so their recycle bin
  applies); otherwise it deletes the file itself. Either way it then asks Sonarr/Radarr to rescan
  the series or movie (found by folder for hand-queued files), and they handle the missing file.
  It refuses if the file changed or was queued again since the check, as it may be a new copy.
  The row then shows **Deleted** with what happened.

If `WEBHOOK_TOKEN` is set, the buttons that change the queue or delete files need it too: open the page as
`http://<lxc-ip>:8585/?token=<value>` (bookmark that). Without it, those buttons say the token is
missing; viewing still works.

From the shell, `docker exec d3converter d3converter queue <file>...` adds files the same way.
The queue can also be managed over HTTP (add `?token=<value>` / `&token=<value>` if a token is set):
`GET /api/queue` lists it in order, `POST /api/queue/<id>/move?to=up|down|top|bottom` reorders,
and `DELETE /api/queue/<id>` removes a queued job. `POST /api/jobs/<id>/delete` deletes a
Rejected / Needs review file as the button does.
`d3converter process <file>` runs one file directly in the shell, without the UI or the
Sonarr/Radarr calls.

## Dry run

Set `DRY_RUN=true` to try it safely: the processor does everything except replacing or
deleting files and calling Sonarr/Radarr, and the history shows what it would have done.
The live deployment runs with `DRY_RUN=false`.
