# D3 Converter

A small, opinionated media processor for Sonarr and Radarr imports. It is a lightweight
alternative to Tdarr: no flows or plugins, just one fixed pipeline.

For every file Sonarr/Radarr imports it will:

1. Probe the file (codecs, streams, language tags).
2. Listen to each audio track and detect its real language (tags are often wrong).
3. Read each text subtitle track and detect its real language.
4. Keep only English audio and English subtitles.
5. Re-encode the video to HEVC (x265) on the Intel iGPU, unless it is already HEVC.
6. Check the new file is smaller, the same length, and decodes cleanly end to end.
7. Replace the original and tell Sonarr/Radarr to rescan.

If a file has no real English audio, it is deleted, the release is marked failed
(blocklisted), and Sonarr/Radarr are asked to search for another copy.

- Plan and design: [docs/PLAN.md](docs/PLAN.md)
- Proxmox LXC + iGPU setup: [docs/LXC_SETUP.md](docs/LXC_SETUP.md)

## Quick start

```bash
cp .env.example .env              # add Sonarr/Radarr URLs and API keys
cp config/config.example.yml config/config.yml
docker compose up -d --build
```

Then in Sonarr and Radarr: Settings → Connect → + → Webhook
- URL: `http://<lxc-ip>:8585/webhook/sonarr` (or `/webhook/radarr`)
- Triggers: On Import, On Upgrade
- Method: POST

## Web UI

Open `http://<lxc-ip>:8585/` for a dashboard: space saved, converted / rejected / failed
counts, the file being processed with live progress and ETA, a box to queue a file by
path, and a filterable history. From the shell, `d3converter queue <file>...` adds files
the same way (`d3converter process <file>` still runs one file directly, without the UI).

Start with `DRY_RUN=true` in `.env`. The processor then does everything except
replacing or deleting files, and logs what it would have done.
