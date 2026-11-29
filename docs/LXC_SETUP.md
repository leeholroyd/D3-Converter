# Proxmox LXC setup for the Intel iGPU

D3 Converter runs in its own LXC (`d3converter`) with the iGPU render node
(`/dev/dri/renderD128`) passed through and Docker inside. The iGPU on this host is
Coffee Lake (Gen9); it does HEVC 8 and 10-bit encode and decode in hardware.

## Quick route: the script

On the Proxmox host, as root:

```bash
bash scripts/create-lxc.sh
```

It creates a Debian 12 LXC, copying the storage, network, unprivileged setting, media mount
points (`mpX`, i.e. `/mnt/user/TVShows` and `/mnt/user/Movies`) and ID mapping from an existing
LXC (`mediamanager` by default). It then passes through `/dev/dri/renderD128` with the LXC's
`render` group, enables nesting and keyctl, installs Docker, and, when run in a terminal,
asks you to set a root password for the Proxmox console (optional: skip it and use
`pct enter <id>`). It prints the LXC's IP at the end.

Overrides: `SRC_NAME`, `NAME`, `CORES` (4), `MEMORY` (4096), `DISK_GB` (16), `CTID`, e.g.
`SRC_NAME=plex CORES=6 bash scripts/create-lxc.sh`.

Then add the LXC to Komodo and deploy the stack: see [KOMODO.md](KOMODO.md).

## Manual route

### 1. On the Proxmox host

```bash
ls -l /dev/dri
# expect card0 (or card1) and renderD128
```

### 2. Pass the GPU into the LXC

**Proxmox 8.2 or newer (recommended, works unprivileged).** In the web UI: select the LXC →
**Resources** → **Add** → **Device Passthrough**
- Device path: `/dev/dri/renderD128`
- GID in CT: the `render` group ID inside the LXC (`getent group render` in the LXC, often
  `104` or `993`)

**Older Proxmox** (edit `/etc/pve/lxc/<id>.conf`):

```
lxc.cgroup2.devices.allow: c 226:0 rwm
lxc.cgroup2.devices.allow: c 226:128 rwm
lxc.mount.entry: /dev/dri dev/dri none bind,optional,create=dir
```
For an unprivileged LXC this also needs ID mapping or `chmod 666` on the host's render node,
so Device Passthrough is much easier.

**Docker in an LXC:** under **Options → Features**, enable **nesting** (and **keyctl** for
unprivileged). Restart the LXC.

### 3. Media mounts

Add mount points for `/mnt/user/TVShows` and `/mnt/user/Movies` (same paths inside the LXC).
The compose file mounts both at the same paths in the container. If Sonarr/Radarr see
different paths (e.g. `/tv`), add `path_mappings` in `config/config.yml`.

## Checks

Inside the LXC:

```bash
ls -l /dev/dri           # renderD128 should be there
```

Inside the container (after deploying):

```bash
docker exec d3converter vainfo --display drm --device /dev/dri/renderD128
# look for VAProfileHEVCMain10 : VAEntrypointEncSlice
docker exec d3converter d3converter selftest
```

All four selftest lines should say OK: 10-bit encode, making an H.264 test clip, full-GPU
H.264 → HEVC transcode, and GPU HEVC decode (used by verify). If only the full-GPU line fails,
encoding still works through the CPU-decode fallback, just slower.

## Permissions

The container starts as root only to make `/data` writable and look up the groups that own
the `/dev/dri` nodes, then drops to `PUID`/`PGID`. `RENDER_GID` is not needed. Use the
`PUID`/`PGID` of the user that owns the media so replaced files keep the right ownership.
