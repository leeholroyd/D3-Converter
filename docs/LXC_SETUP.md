# Proxmox LXC setup for the Intel iGPU

The container needs the iGPU render node (`/dev/dri/renderD128`) and Docker inside the LXC.

## 1. On the Proxmox host

Check the GPU is visible:

```bash
ls -l /dev/dri
# expect card0 (or card1) and renderD128
```

## 2. Pass the GPU into the LXC

### Proxmox 8.2 or newer (recommended, works unprivileged)

In the web UI: select the LXC → **Resources** → **Add** → **Device Passthrough**
- Device path: `/dev/dri/renderD128`
- GID in CT: the `render` group ID inside the LXC (find it with `getent group render` in the LXC,
  often `104` or `993`)

Optionally add `/dev/dri/card0` the same way (with the `video` group GID).

### Older Proxmox (edit `/etc/pve/lxc/<id>.conf`)

```
lxc.cgroup2.devices.allow: c 226:0 rwm
lxc.cgroup2.devices.allow: c 226:128 rwm
lxc.mount.entry: /dev/dri dev/dri none bind,optional,create=dir
```
For an unprivileged LXC this also needs ID mapping or `chmod 666` on the host's render node,
so the Device Passthrough method above is much easier.

### Docker in an LXC
Under **Options → Features**, enable **nesting** (and **keyctl** for unprivileged).

Restart the LXC.

## 3. Check inside the LXC

```bash
ls -l /dev/dri           # renderD128 should be there
getent group render      # optional: the container finds the GPU groups itself
```

## 4. Check inside the D3 Converter container

```bash
docker compose exec d3converter vainfo --display drm --device /dev/dri/renderD128
# look for VAProfileHEVCMain10 : VAEntrypointEncSlice
docker compose exec d3converter d3converter selftest
# all four lines should say OK; if the full-GPU line fails, encoding falls back to CPU decode
```

## 5. Media mounts

Media lives at `/mnt/user/TVShows` in the LXC. The compose file mounts it at the same path
in the container. If Sonarr sees a different path (e.g. `/tv`), add a path mapping in
`config/config.yml`.

The container runs as `PUID`/`PGID` from `.env`; use the same user that owns the media so
replaced files keep the right ownership.
