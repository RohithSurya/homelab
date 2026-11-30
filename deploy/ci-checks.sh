#!/usr/bin/env bash
# ci-checks.sh: everything a change must pass before it may deploy. Runs on the Jetson runner
# (and by hand: deploy/ci-checks.sh). Needs only Docker -- no secrets, no running stacks.
set -euo pipefail
cd "$(dirname "$0")/.."
fails=0
step() { printf '\n== %s\n' "$1"; }
run() { if "$@"; then echo "   ok"; else echo "   FAILED"; fails=$((fails + 1)); fi; }

step "shell scripts (shellcheck)"
run docker run --rm -v "$PWD:/mnt" -w /mnt koalaman/shellcheck:v0.10.0 -x -S warning \
  deploy/*.sh infra/runner/*.sh infra/hosts/*/*.sh stacks/*/post-deploy.sh stacks/*/pre-up.sh \
  stacks/exposer/caddy/image/geoip stacks/exposer/caddy/image/geoip-entrypoint \
  stacks/langfuse/retention/retention.sh \
  stacks/exposer/crowdsec/hub-refresh

step "GitHub workflows (actionlint)"
run docker run --rm -v "$PWD:/repo" -w /repo rhysd/actionlint:1.7.7 -no-color -oneline

step "python syntax (deploy tooling)"
run python3 -m py_compile deploy/envvault.py

step "compose files, every stack x env"
for d in stacks/*/; do
  s=$(basename "$d")
  for env in default prod dev; do
    [ "$env" = default ] || [ -f "$d/compose.$env.yaml" ] || [ -f "$d/env/$env.env" ] || continue
    tmp=$(mktemp -d); cp -a "$d/." "$tmp/"
    # placeholders stand in for the secrets: the shape is checked, not the values
    sed -E -e 's/^([A-Z_]*(LOCATION|PATH|DIR))=\{\{vault:[A-Za-z0-9_]+\}\}/\1=.\/ci-placeholder/' \
           -e 's/\{\{vault:[A-Za-z0-9_]+\}\}/ci-placeholder/' "$d/env.tpl" > "$tmp/.env"
    a=(--project-directory "$tmp" -f "$(ls "$tmp"/docker-compose.y*ml)" --env-file "$tmp/.env")
    if [ "$env" != default ]; then
      [ -f "$tmp/compose.$env.yaml" ] && a+=(-f "$tmp/compose.$env.yaml")
      [ -f "$tmp/env/$env.env" ] && a+=(--env-file "$tmp/env/$env.env")
    fi
    printf '   %-14s %-8s' "$s" "$env"
    if docker compose "${a[@]}" config -q 2>"$tmp/err"; then echo ok; else echo "FAILED: $(tail -1 "$tmp/err")"; fails=$((fails + 1)); fi
    # every container caps its log: docker's json-file default grows without limit (bazarr: 300 MB in 6 days)
    uncapped=$(docker compose "${a[@]}" config --format json 2>/dev/null | python3 -c '
import json, sys
svc = json.load(sys.stdin)["services"]
print(" ".join(n for n, s in svc.items() if not (s.get("logging") or {}).get("options", {}).get("max-size")))')
    if [ -n "$uncapped" ]; then echo "   $s $env: no logging max-size on: $uncapped"; fails=$((fails + 1)); fi
    # every ghcr.io image prod pulls must exist. Renovate bumps one tag and derived ones follow
    # (immich: IMMICH_VERSION -> server AND machine-learning:<v>-openvino); v3.4.2 shipped the
    # server without the -openvino image, CI passed, Renovate merged it, and every deploy failed.
    if [ "$env" = prod ]; then
      for img in $(docker compose "${a[@]}" config --format json 2>/dev/null | python3 -c '
import json, sys
svc = json.load(sys.stdin)["services"]
print("\n".join(sorted({s["image"] for s in svc.values() if s.get("image", "").startswith("ghcr.io/") and "build" not in s})))'); do
        # Only a definite "not found" fails. A registry/network hiccup (429, timeout) is retried and
        # then just warned about: the first version of this check failed CI on images that existed.
        err=""
        for _ in 1 2 3; do
          if err=$(timeout 60 docker manifest inspect "$img" 2>&1 >/dev/null); then err=""; break; fi
          sleep 5
        done
        if [ -n "$err" ]; then
          if grep -qiE 'manifest unknown|not found|no such manifest' <<<"$err"; then
            echo "   $s $env: image not found in the registry: $img"; fails=$((fails + 1))
          else
            echo "   $s $env: (warning) could not check $img: $(tail -1 <<<"$err" | cut -c1-120)"
          fi
        fi
      done
    fi
    rm -rf "$tmp"
  done
done

step "media-bridge unit tests"
run docker build -q -t homelab-media-bridge:ci stacks/media-server/media-bridge >/dev/null
# The tests mount the source tree, so they can't see a module the IMAGE lacks: an explicit COPY list
# left bookpair.py out and the 2026-11-29 deploy rolled back on an unhealthy media-bridge. Check that
# every module main.py imports is IN the built image (find_spec only -- nothing runs, no env needed).
run docker run --rm --entrypoint python homelab-media-bridge:ci -c '
import ast, importlib.util, sys
tree = ast.parse(open("/app/main.py").read())
mods = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
mods |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
missing = sorted(m for m in mods if importlib.util.find_spec(m) is None)
print("   main.py imports missing from the image:", missing) if missing else None
sys.exit(1 if missing else 0)'
run docker run --rm --user "$(id -u):$(id -g)" -v "$PWD/stacks/media-server/media-bridge:/app" -w /app \
  --entrypoint python homelab-media-bridge:ci -m unittest discover -s tests

step "Caddy config (exposer; the local image with the geo filter + WAF plugins)"
run docker build -q -t caddy-geo-local:ci stacks/exposer/caddy/image >/dev/null
geo=$(sed -n 's/^ *- GEO_ALLOW_COUNTRIES=//p' stacks/exposer/docker-compose.yaml)
run docker run --rm -e GEO_ALLOW_COUNTRIES="$geo" -e CROWDSEC_CADDY_BOUNCER_KEY=ci-placeholder -v "$PWD/stacks/exposer/caddy:/etc/caddy:ro" caddy-geo-local:ci \
  caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile

step "every public vhost imports geo_filter and waf (exposer)"
geo_imports() {  # a site file with security_headers (= public) must import geo_filter and waf as often
  local f s ok=0
  for f in stacks/exposer/caddy/sites.d/*.caddy; do
    for s in geo_filter waf; do
      if [ "$(grep -c 'import security_headers' "$f")" != "$(grep -c "import $s\$" "$f")" ]; then
        echo "   $f: a public site block without 'import $s'"; ok=1
      fi
    done
  done
  return "$ok"
}
run geo_imports

step "Alloy configs (logging, log-agent, langfuse otel-relay)"
run cmp stacks/logging/alloy/common.alloy stacks/log-agent/alloy/common.alloy
alloy_img=$(sed -n 's/^ *image: *\(grafana\/alloy:[^ ]*\).*/\1/p' stacks/log-agent/docker-compose.yml)
alloy_ok() {  # alloy_ok <file>...: the files as one config dir, as the stack mounts them
  local tmp rc=0; tmp=$(mktemp -d); cp "$@" "$tmp/"; chmod -R a+rX "$tmp"
  docker run --rm -e LOKI_URL=http://x/loki/api/v1/push -e LOKI_PASSWORD=x -e HOST_LABEL=ci \
    -v "$tmp:/etc/alloy:ro" "$alloy_img" validate /etc/alloy || rc=1
  rm -rf "$tmp"; return "$rc"
}
run alloy_ok stacks/logging/alloy/*.alloy
run alloy_ok stacks/log-agent/alloy/*.alloy
relay_ok() {
  docker run --rm -e LANGFUSE_PUBLIC_KEY=x -e LANGFUSE_SECRET_KEY=x \
    -v "$PWD/stacks/langfuse/otel-relay:/etc/relay:ro" "$alloy_img" validate /etc/relay
}
run relay_ok

step "result"
[ "$fails" = 0 ] && echo "all checks passed" || { echo "$fails check(s) failed"; exit 1; }
