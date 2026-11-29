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
- Deploying with Komodo: [docs/KOMODO.md](docs/KOMODO.md)

## Quick start

The image is built by GitHub Actions and published to `ghcr.io/leeholroyd/d3-converter`.

```bash
cp .env.example .env              # add Sonarr/Radarr URLs and API keys
docker compose pull && docker compose up -d
```

`config/config.yml` is optional (copy `config/config.example.yml` to tune quality or map
paths). To build from source instead of pulling:
`docker compose -f docker-compose.yml -f compose.build.yml up -d --build`.

Deploying with Komodo: see [docs/KOMODO.md](docs/KOMODO.md).

Then in Sonarr and Radarr: Settings → Connect → + → Webhook
- URL: `http://<lxc-ip>:8585/webhook/sonarr` (or `/webhook/radarr`)
- Triggers: On Import, On Upgrade
- Method: POST

## Web UI

Open `http://<lxc-ip>:8585/` for a dashboard: space saved, converted / rejected / failed
counts, the file being processed with its step (e.g. "Step 4/6 · Encoding"), progress and ETA, a box to queue a file by
path, and a filterable history. From the shell, `d3converter queue <file>...` adds files
the same way (`d3converter process <file>` still runs one file directly, without the UI).

Start with `DRY_RUN=true` in `.env`. The processor then does everything except
replacing or deleting files, and logs what it would have done.
