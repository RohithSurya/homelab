#!/usr/bin/env bash
# HP: the 10 TB media disk (WD Elements, USB) becomes the media stack's whole /data (DATA_ROOT).
#   sudo bash infra/hosts/hp/hp-media-disk.sh            # the switch (stops + restarts media-server)
#   sudo bash infra/hosts/hp/hp-media-disk.sh --wipe     # only for a NEW, unformatted disk
#
# Why: downloads, new movies and TV on ONE filesystem, so every import (bridge -> Radarr/Sonarr/fresh)
# is an instant rename again instead of a copy between disks. Layout after the switch:
#   /mnt/media2                      the 10 TB disk (ext4 `movies2`)
#   /mnt/media2/data                 DATA_ROOT: blackhole, downloads, work, media/{movies-2,tv,...}
#   /mnt/media2/data/media/movies-new  bind of the 2 TB disk's movies-new (old movies, until they expire)
#   /mnt/media2/data/media/movies{,-private}  the Jetson's old movies (NFS v3, automount)
# Before the switch the disk was mounted at /mnt/media/data/media/movies-2, and everything except the
# old movies was copied into its hidden .data/ while the stack ran (rsync -aHx, 2026-12-09). This script
# stops the stack, syncs what changed since, moves the mounts, points env/prod.env at the new
# DATA_ROOT and starts the stack again. Safe to re-run: each step checks before it acts.
# The 2 TB disk's copies (tv, downloads, audiobooks, ...) are NOT deleted here -- do that after a check.
set -euo pipefail

DISK_SERIAL="4DGYBB8Z"            # WD Elements 10 TB (WD100EZAZ), added 2026-12-09
LABEL="movies2"
NEW=/mnt/media2
OLD_MP=/mnt/media/data/media/movies-2          # where the disk was mounted before the switch
OLD_DATA=/mnt/media/data
STACK=/srv/homelab/media-server
JETSON=10.0.0.179
NFS_SRC=/home/rosurya/media-server/data/media
NFS_OPTS="nfsvers=3,soft,timeo=100,retrans=3,noatime,_netdev,nofail,x-systemd.automount,x-systemd.mount-timeout=20s,x-systemd.idle-timeout=0"
DROPIN=/etc/systemd/system/docker.service.d/11-require-media-disk.conf
EXCLUDES=(--exclude=/media/movies-new --exclude=/media/movies --exclude=/media/movies-private
          --exclude=/media/movies-2 --exclude=/.recycle-radarr)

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
mountpoint -q /mnt/media || { echo "/mnt/media (the 2 TB disk) is not mounted -- stopping"; exit 1; }
if ! grep -qx "$LABEL" <<<"$(lsblk -no LABEL "$DEV")"; then
  [ "$WIPE" = yes ] || { echo "not formatted for us yet: re-run with --wipe to ERASE it"; exit 1; }
  for p in $(lsblk -lnpo NAME "$DEV"); do umount "$p" 2>/dev/null || true; done
  wipefs -a "$DEV"
  parted -s "$DEV" mklabel gpt mkpart "$LABEL" ext4 1MiB 100%
  udevadm settle
  mkfs.ext4 -F -q -m 0 -T largefile -L "$LABEL" "${DEV}1"   # no root reserve; 1 inode per MiB
  udevadm settle
fi
uuid=$(blkid -s UUID -o value "/dev/disk/by-label/$LABEL")

dc() {
  docker compose --project-directory "$STACK" -f "$STACK/docker-compose.yaml" -f "$STACK/compose.prod.yaml" \
    --env-file "$STACK/.env" --env-file "$STACK/env/prod.env" "$@"
}

# ------------------------------------------------------------------ 1. stop, final sync (old layout)
if mountpoint -q "$OLD_MP"; then
  say "stop media-server"
  dc stop
  say "final sync of the data folder (only what changed since the first copy)"
  install -d -o 1000 -g 1000 "$OLD_MP/.data"
  rsync -aHx --delete "${EXCLUDES[@]}" "$OLD_DATA/" "$OLD_MP/.data/"
  # movies placed on the disk before the switch (top level of the old mount) -> data/media/movies-2
  install -d -o 1000 -g 1000 "$OLD_MP/.data/media/movies-2"
  for d in "$OLD_MP"/* "$OLD_MP"/.moving; do
    [ -e "$d" ] || continue
    case "$(basename "$d")" in lost+found) continue ;; esac
    if [ "$(basename "$d")" = .moving ]; then rmdir "$d" 2>/dev/null || echo "left $d (not empty)"; continue; fi
    mv -n "$d" "$OLD_MP/.data/media/movies-2/" && echo "moved $(basename "$d") into movies-2/"
  done
  say "unmount the disk from its old place"
  umount "$OLD_MP" || { echo "$OLD_MP is busy (lsof +D $OLD_MP) -- fix and re-run"; exit 1; }
fi
if [ -d "$OLD_MP" ] && ! mountpoint -q "$OLD_MP"; then chattr -i "$OLD_MP"; rmdir "$OLD_MP"; fi
rm -f /etc/systemd/system/docker.service.d/11-require-movies-disk.conf

# ------------------------------------------------------------------ 2. mount at /mnt/media2
say "mount at $NEW"
sed -i "\|^UUID=$uuid |d" /etc/fstab
echo "UUID=$uuid  $NEW  ext4  defaults,noatime,nofail,x-systemd.device-timeout=30s  0 2" >> /etc/fstab
if ! mountpoint -q "$NEW"; then
  mkdir -p "$NEW"
  chattr +i "$NEW"               # nothing can write into the folder while the disk is NOT mounted
fi
systemctl daemon-reload
mountpoint -q "$NEW" || mount "$NEW"
chown 1000:1000 "$NEW"
if [ -d "$NEW/.data" ] && [ ! -e "$NEW/data" ]; then mv "$NEW/.data" "$NEW/data"; fi
rm -f "$NEW/data/.ignore"
[ -d "$NEW/data/media/tv" ] || { echo "$NEW/data/media/tv missing -- the copy didn't happen? stopping"; exit 1; }

# ------------------------------------------------------------------ 3. the old movies inside the new tree
say "old movies: bind (2 TB disk) + NFS (Jetson)"
for d in movies-new movies movies-private; do
  p="$NEW/data/media/$d"
  if ! mountpoint -q "$p"; then
    mkdir -p "$p"; chown 1000:1000 "$p"; chattr +i "$p"
  fi
done
# the Jetson's NFS movies move from the old tree to the new one
for d in movies movies-private; do
  umount -l "$OLD_DATA/media/$d" 2>/dev/null || true      # the NFS mount (if mounted)
  umount -l "$OLD_DATA/media/$d" 2>/dev/null || true      # and its autofs trigger
  sed -i "\| $OLD_DATA/media/$d nfs |d" /etc/fstab
  grep -qF " $NEW/data/media/$d nfs " /etc/fstab || \
    echo "$JETSON:$NFS_SRC/$d $NEW/data/media/$d nfs $NFS_OPTS 0 0" >> /etc/fstab
done
grep -qF " $NEW/data/media/movies-new none bind" /etc/fstab || \
  echo "$OLD_DATA/media/movies-new $NEW/data/media/movies-new none bind,nofail,x-systemd.requires-mounts-for=/mnt/media,x-systemd.requires-mounts-for=$NEW 0 0" >> /etc/fstab
systemctl daemon-reload
mountpoint -q "$NEW/data/media/movies-new" || mount "$NEW/data/media/movies-new"
systemctl restart remote-fs.target

# Docker must not start without the 10 TB disk and the old movies' bind
mkdir -p /etc/systemd/system/docker.service.d
cat > "$DROPIN" <<EOF
[Unit]
RequiresMountsFor=$NEW $NEW/data/media/movies-new
EOF
systemctl daemon-reload

# ------------------------------------------------------------------ 4. the stack on the new DATA_ROOT
say "media-server on DATA_ROOT=$NEW/data"
owner=$(stat -c %u:%g "$STACK/env/prod.env")
sed -i "s|^DATA_ROOT=.*|DATA_ROOT=$NEW/data|; s|^DATA_HOST_PATH=.*|DATA_HOST_PATH=$NEW/data|" "$STACK/env/prod.env"
chown "$owner" "$STACK/env/prod.env"            # the pipeline rewrites it on the next deploy
grep -E '^DATA_(ROOT|HOST_PATH)=' "$STACK/env/prod.env"
[ -x "$STACK/pre-up.sh" ] && "$STACK/pre-up.sh"
# same as deploy/deploy.sh step 5, incl. the gluetun rule (a recreated gluetun -> recreate its netns)
gl_before=$(docker inspect -f '{{.Id}}' gluetun 2>/dev/null || true)
dc up -d --remove-orphans --wait --wait-timeout 600 || echo "WARNING: not every service reported healthy yet"
gl_after=$(docker inspect -f '{{.Id}}' gluetun 2>/dev/null || true)
if [ -n "$gl_before" ] && [ "$gl_before" != "$gl_after" ]; then
  dc up -d --force-recreate --no-deps --wait --wait-timeout 300 prowlarr flaresolverr sonarr radarr chaptarr shelfmark
fi

say "check"
findmnt -o TARGET,SOURCE,FSTYPE "$NEW" "$NEW/data/media/movies-new"
printf 'NFS movies (Jetson): %s folders\n' "$(find "$NEW/data/media/movies/" -mindepth 1 -maxdepth 1 | wc -l)"
for c in radarr sonarr jellyfin media-bridge; do
  echo "-- $c"
  docker exec "$c" sh -c 'df -h /data/media/movies-2 /data/media/tv /data/media/movies-new 2>/dev/null | tail -n +2; [ -d /data/downloads ] && df -h /data/downloads | tail -1' || echo "(not running)"
done
echo
echo "Rollback: set DATA_ROOT/DATA_HOST_PATH back to $OLD_DATA in $STACK/env/prod.env and 'docker compose up -d'"
echo "(the 2 TB disk still holds every original)."
