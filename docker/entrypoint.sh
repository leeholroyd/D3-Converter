#!/bin/sh
# Start as root, make /data writable, then drop to PUID:PGID with access to the iGPU.
set -e
PUID="${PUID:-1000}"
PGID="${PGID:-1000}"

if [ "$(id -u)" = "0" ]; then
  mkdir -p /data /config
  chown "$PUID:$PGID" /data
  # Join whatever groups own the GPU device nodes (render/video), plus RENDER_GID if set.
  GRPS="$PGID"
  for dev in /dev/dri/renderD* /dev/dri/card*; do
    if [ -e "$dev" ]; then GRPS="$GRPS,$(stat -c %g "$dev")"; fi
  done
  if [ -n "$RENDER_GID" ]; then GRPS="$GRPS,$RENDER_GID"; fi
  GRPS=$(echo "$GRPS" | tr ',' '\n' | sort -un | paste -sd, -)
  exec setpriv --reuid="$PUID" --regid="$PGID" --groups="$GRPS" --inh-caps=-all \
    env HOME=/data "$@"
fi
exec "$@"
