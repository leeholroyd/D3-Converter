#!/usr/bin/env bash
# Run on the Proxmox host as root. Creates the d3converter LXC, copying mount
# points from an existing LXC (default: mediamanager). Changes nothing else.
set -euo pipefail

SRC_NAME="${SRC_NAME:-mediamanager}"
NAME="${NAME:-d3converter}"
CORES="${CORES:-4}"
MEMORY="${MEMORY:-4096}"
DISK_GB="${DISK_GB:-16}"
CTID="${CTID:-$(pvesh get /cluster/nextid)}"

SRC_ID=$(pct list | awk -v n="$SRC_NAME" '$NF==n {print $1}')
[ -n "$SRC_ID" ] || { echo "No LXC named $SRC_NAME"; exit 1; }
SRC_CONF=$(pct config "$SRC_ID")
echo "Copying settings from $SRC_NAME (CT $SRC_ID)"

STORAGE=$(echo "$SRC_CONF" | awk -F'[ :]+' '/^rootfs:/ {print $2}')
UNPRIV=$(echo "$SRC_CONF" | awk '/^unprivileged:/ {print $2}'); UNPRIV=${UNPRIV:-0}
NET0=$(echo "$SRC_CONF" | sed -n 's/^net0: //p' | sed -E 's/,?hwaddr=[^,]*//; s/,?ip=[^,]*//; s/,?gw=[^,]*//')
NET0="${NET0},ip=dhcp"

pveam update >/dev/null
TEMPLATE=$(pveam available --section system | awk '/debian-12-standard/ {print $2}' | sort -V | tail -1)
pveam list local | grep -q "$TEMPLATE" || pveam download local "$TEMPLATE"

pct create "$CTID" "local:vztmpl/$TEMPLATE" \
  --hostname "$NAME" --cores "$CORES" --memory "$MEMORY" --swap 1024 \
  --rootfs "${STORAGE}:${DISK_GB}" --net0 "$NET0" \
  --unprivileged "$UNPRIV" --features nesting=1,keyctl=1 --onboot 1

# Copy bind mount points (mpX lines)
echo "$SRC_CONF" | grep -E '^mp[0-9]+:' | while IFS= read -r line; do
  key=${line%%:*}; val=${line#*: }
  echo "  mount $key: $val"
  pct set "$CTID" "-$key" "$val"
done

# Copy idmap lines if the source uses them (needed for unprivileged media perms)
CONF=/etc/pve/lxc/$CTID.conf
grep -E '^lxc\.idmap' "/etc/pve/lxc/$SRC_ID.conf" >> "$CONF" || true

pct start "$CTID"
sleep 5
RENDER_GID=$(pct exec "$CTID" -- getent group render | cut -d: -f3)
pct stop "$CTID"
pct set "$CTID" -dev0 "/dev/dri/renderD128,gid=${RENDER_GID}"
pct start "$CTID"
sleep 5

pct exec "$CTID" -- bash -c 'apt-get update -qq && apt-get install -y -qq curl git ca-certificates >/dev/null && curl -fsSL https://get.docker.com | sh >/dev/null'
pct exec "$CTID" -- ls -l /dev/dri

if [ -t 0 ]; then
  echo "Set a root password for the LXC (used by the Proxmox console):"
  pct exec "$CTID" -- passwd || echo "Password not set; use 'pct enter $CTID' instead."
fi

IP=$(pct exec "$CTID" -- hostname -I | awk '{print $1}')
echo
echo "Done: CT $CTID ($NAME) at $IP, render GID $RENDER_GID"
echo "Next: add this LXC to Komodo and deploy the stack (docs/KOMODO.md)."
