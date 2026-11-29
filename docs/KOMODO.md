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
# Optional: webhooks must then call ...?token=<value>, and the web UI's queue buttons need
# the page opened as http://<lxc-ip>:8585/?token=<value>
WEBHOOK_TOKEN=
# Keep history from the old deployment:
DATA_DIR=/opt/d3-converter/data
CONFIG_DIR=/opt/d3-converter/config
```

Deploy. The UI is on `http://<lxc-ip>:8585/`. Then add the webhooks in Sonarr and Radarr
(see the README) and run `docker exec d3converter d3converter selftest` to check the GPU.

The compose file mounts `/mnt/user/TVShows` and `/mnt/user/Movies`; override with `TV_DIR` /
`MOVIES_DIR` only if the LXC uses other paths.

## 3. Updating

Merge to `main`, wait for the "Docker image" action to finish (about 5 minutes), then
**Redeploy** the stack in Komodo (or turn on Komodo's "Poll for updates" / auto update
for the stack so it picks up new `latest` images by itself).

## Testing a branch before merging

Every build also gets a `sha-<commit>` tag (a branch can be built with the "Docker image"
action's **Run workflow** button). Set `D3_TAG=sha-<commit>` in the stack's Environment,
ideally with `DRY_RUN=true`, redeploy, and check it. Remove `D3_TAG` (back to `latest`) when done.

## SBOM

Each pushed image carries an SBOM and build provenance attestation, and the "Docker image"
action saves an SPDX SBOM (`d3-converter-sbom.spdx.json`) as a workflow artifact. To read the
attached one:

```bash
docker buildx imagetools inspect ghcr.io/leeholroyd/d3-converter:latest --format '{{ json .SBOM }}'
```

## Moving from the hand-built deployment

1. `cd /opt/d3-converter && docker compose down` (the job history in `./data` is kept).
2. Create the Stack above with `DATA_DIR` / `CONFIG_DIR` pointing at the old folders.
3. Deploy.

## Notes

- The container starts as root only to fix ownership of `/data` and find the GPU's
  groups, then drops to `PUID:PGID`. `RENDER_GID` is no longer needed.
- The old route (git clone into `/opt/d3-converter` and build on the host) still works but is
  secondary; use it only for local changes. To build from source instead of pulling:
  `docker compose -f docker-compose.yml -f compose.build.yml up -d --build`.
