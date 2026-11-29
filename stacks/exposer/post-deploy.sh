#!/usr/bin/env bash
# Run by deploy/deploy.sh after `up`: Caddy, fail2ban and CrowdSec read their config only at start
# or reload, and their config files are bind-mounted, so a deploy that only changes those files
# recreates nothing. Reload all three so every change takes effect. Caddy's and fail2ban's reloads
# are no-ops when nothing changed; CrowdSec's (SIGHUP) briefly pauses the WAF (~5 s, requests pass
# unchecked meanwhile -- fail-open).
set -euo pipefail
docker exec caddy caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile 2>&1 | grep -iv 'not formatted' || true
# crazymax/fail2ban symlinks each /data/filter.d/*.conf into /etc/fail2ban/filter.d only at container
# start, so a filter added by a deploy is invisible to the reload ("Unable to read the filter" --
# the audiobookshelf jail, 2026-11-29). Link any missing ones first. (jail.d is a dir symlink: fine.)
docker exec fail2ban sh -c 'for f in /data/filter.d/*.conf; do t=/etc/fail2ban/filter.d/${f##*/}; [ -e "$t" ] || ln -s "$f" "$t"; done'
docker exec fail2ban fail2ban-client reload >/dev/null
docker exec crowdsec sh -c 'kill -HUP "$(pidof crowdsec)"'
echo "caddy + fail2ban + crowdsec reloaded"
