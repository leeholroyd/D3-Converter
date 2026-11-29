# Deploying with Komodo

Every push to `main` builds an image and publishes it to
`ghcr.io/leeholroyd/d3-converter:latest` (plus a `sha-<commit>` tag; `v*` git tags
also get a version tag). The build runs in GitHub Actions; see
`.github/workflows/docker.yml`.

## 1. Let Komodo pull the image

The repo is private, so the image is private too. Either:

- **Give Komodo a token (keeps it private).** On GitHub create a classic token at
  Settings → Developer settings → Personal access tokens → Tokens (classic) with only
  `read:packages`. In Komodo: Settings → Providers → add a **Registry account** for
  `ghcr.io`, username `leeholroyd`, the token as password.
- **Or make the package public.** GitHub → your profile → Packages → d3-converter →
  Package settings → Change visibility. The code stays private.

## 2. Create the Stack

In Komodo: Stacks → New Stack.

- **Server:** the d3converter LXC (it needs the Komodo Periphery agent).
- **Source:** Git repo `leeholroyd/d3-converter`, branch `main`, compose file
  `docker-compose.yml` (needs a Git account in Komodo for the private repo), *or* paste
  the contents of `docker-compose.yml` into the UI-defined compose box.
- **Registry:** pick the ghcr.io account from step 1 (skip if the package is public).
- **Environment:** paste and fill in:

```
TZ=Europe/London
PUID=1000
PGID=1000
DRY_RUN=false
SONARR_URL=http://<sonarr-host>:8989
SONARR_API_KEY=
RADARR_URL=http://<radarr-host>:7878
RADARR_API_KEY=
# Keep history from the old deployment:
DATA_DIR=/opt/d3-converter/data
CONFIG_DIR=/opt/d3-converter/config
```

Deploy. The UI is on port 8585 as before.

## 3. Updating

Merge to `main`, wait for the "Docker image" action to finish (about 5 minutes), then
**Redeploy** the stack in Komodo (or turn on Komodo's "Poll for updates" / auto update
for the stack so it picks up new `latest` images by itself).

## Moving from the hand-built deployment

1. `cd /opt/d3-converter && docker compose down` (the job history in `./data` is kept).
2. Create the Stack above with `DATA_DIR` / `CONFIG_DIR` pointing at the old folders.
3. Deploy.

## Notes

- The container starts as root only to fix ownership of `/data` and find the GPU's
  groups, then drops to `PUID:PGID`. `RENDER_GID` is no longer needed.
- To build from source on the host instead of pulling:
  `docker compose -f docker-compose.yml -f compose.build.yml up -d --build`.
