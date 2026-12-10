#!/usr/bin/env bash
# Run by deploy/deploy.sh just before `compose up`, from the deployed stack dir.
# Docker creates a missing bind-mount source as root:root, which a `user: "1000:1000"` service
# then can't write to. So create the ones a fresh service needs here, owned by the *arr user.
set -euo pipefail
cd "$(dirname "$0")"

data_root=$(sed -n 's/^DATA_ROOT=//p' env/prod.env 2>/dev/null | tail -1)
data_root=${data_root:-./data}

for d in audiobookshelf/config audiobookshelf/metadata seerr/config \
         "$data_root/media/audiobooks" "$data_root/media/ebooks" \
         "$data_root/blackhole/chaptarr" "$data_root/downloads/chaptarr"; do
  [ -d "$d" ] || install -d -o 1000 -g 1000 -m 775 "$d"
done

# Storyteller's token-signing key: generated once, never in git or Bitwarden (it only signs its own
# login tokens -- losing it just logs everyone out). Kept with its state, so it is backed up with it.
for d in storyteller storyteller-models; do
  [ -d "$d" ] || install -d -o 1000 -g 1000 -m 775 "$d"
done
if [ ! -s storyteller/secret_key ]; then
  (umask 077; head -c 32 /dev/urandom | base64 > storyteller/secret_key)
  chown 1000:1000 storyteller/secret_key
fi
