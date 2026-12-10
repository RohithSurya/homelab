#!/usr/bin/env bash
# HP: the second movie disk (WD Elements 10 TB, USB) as the media stack's `movies-2` folder.
# Run once: sudo bash infra/hosts/hp/hp-movies-disk.sh --wipe   (safe to re-run without --wipe)
#
# The disk is found by its serial, never by /dev/sdX. It is formatted only when it has no
# partition labelled `movies2` yet AND --wipe is given. It is mounted INSIDE the media data
# tree (/mnt/media/data/media/movies-2), so every container sees it as /data/media/movies-2:
# their /data binds use rslave propagation (compose.prod.yaml), like the Jetson's NFS movies.
set -euo pipefail

DISK_SERIAL="4DGYBB8Z"            # WD Elements 10 TB (WD100EZAZ), added 2026-12-09
LABEL="movies2"
MP="/mnt/media/data/media/movies-2"

say() { printf '\n== %s\n' "$*"; }
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
WIPE=no; [ "${1:-}" = "--wipe" ] && WIPE=yes

say "disk"
DEV=""
for d in /sys/block/sd*; do
  n=$(basename "$d")
  [ "$(lsblk -dno SERIAL "/dev/$n" 2>/dev/null)" = "$DISK_SERIAL" ] && DEV="/dev/$n"
done
[ -n "$DEV" ] || { echo "disk with serial $DISK_SERIAL not found -- stopping"; exit 1; }
echo "disk = $DEV ($(lsblk -dno MODEL,SIZE "$DEV"))"
mountpoint -q /mnt/media || { echo "/mnt/media is not mounted -- stopping"; exit 1; }

if lsblk -no LABEL "$DEV" | grep -qx "$LABEL"; then
  echo "already formatted (label '$LABEL' exists) -- not touching the disk"
else
  echo "Current contents of $DEV:"; lsblk -o NAME,SIZE,FSTYPE,LABEL,MOUNTPOINTS "$DEV"
  [ "$WIPE" = yes ] || { echo "not formatted for us yet: re-run with --wipe to ERASE it"; exit 1; }
  for p in $(lsblk -lnpo NAME "$DEV"); do umount "$p" 2>/dev/null || true; done
  wipefs -a "$DEV"
  parted -s "$DEV" mklabel gpt mkpart "$LABEL" ext4 1MiB 100%
  udevadm settle
  # -m 0: no root reserve on a data disk (5 % = 500 GB). -T largefile: one inode per MiB
  # (~9.5 M) instead of per 16 KiB -- movie folders hold a few big files.
  mkfs.ext4 -F -q -m 0 -T largefile -L "$LABEL" "${DEV}1"
  udevadm settle
fi

say "mount"
# the desktop may have auto-mounted the fresh partition under /media/<user>/ -- undo that
cur=$(findmnt -no TARGET "/dev/disk/by-label/$LABEL" 2>/dev/null | head -1 || true)
[ -n "$cur" ] && [ "$cur" != "$MP" ] && umount "$cur"
uuid=$(blkid -s UUID -o value "/dev/disk/by-label/$LABEL")
if ! mountpoint -q "$MP"; then
  mkdir -p "$MP"
  chown 1000:1000 "$MP"
  chattr +i "$MP"                # nothing can write into the folder while the disk is NOT mounted
fi
grep -q "UUID=$uuid" /etc/fstab || \
  echo "UUID=$uuid  $MP  ext4  defaults,noatime,nofail,x-systemd.device-timeout=30s,x-systemd.requires-mounts-for=/mnt/media  0 2" >> /etc/fstab
systemctl daemon-reload
mountpoint -q "$MP" || mount "$MP"
chown 1000:1000 "$MP"

# Docker must not start without this disk either (Radarr/Jellyfin would see an empty folder).
# Its own drop-in, so re-running hp-setup.sh (10-require-disks.conf) doesn't drop it.
mkdir -p /etc/systemd/system/docker.service.d
cat > /etc/systemd/system/docker.service.d/11-require-movies-disk.conf <<EOF
[Unit]
RequiresMountsFor=$MP
EOF
systemctl daemon-reload

say "done"
lsblk -o NAME,SIZE,FSTYPE,LABEL,MOUNTPOINTS "$DEV"
df -h "$MP"
for c in radarr jellyfin media-bridge; do
  printf '%-13s sees /data/media/movies-2: ' "$c"
  docker exec "$c" sh -c 'df -h /data/media/movies-2 | tail -1' 2>/dev/null || echo "(not running)"
done
