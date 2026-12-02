#!/usr/bin/env bash
# plan.sh <event> [stack|all] [dry_run] [sha]
# Runs on EACH host (HOMELAB_HOST) and prints `items=<json objects, comma-separated>` for GitHub
# Actions: the stacks of THIS host to deploy. deploy.yml joins the hosts' lists into one matrix.
#  push:              enabled stacks whose files changed since their last good deploy on this host
#                     (lib.sh stack_unchanged: $DEPLOY_BASE/<stack>/.deployed vs <sha>, Markdown
#                     aside). Judged against what is deployed, not against this push's diff, so a
#                     merge whose run GitHub cancelled (the concurrency group keeps one waiting run)
#                     is still picked up. Planning per host is what lets this skip the no-op jobs:
#                     each host's .deployed files are only readable there.
#  workflow_dispatch: the requested stack (or all) of this host, changed or not; not-yet-enabled
#                     stacks only with dry_run.
# deploy.sh --if-changed keeps the same check, so a stale plan can never redeploy for nothing.
set -euo pipefail
. "$(dirname "$0")/lib.sh"
event=${1:?usage: plan.sh <event> [stack|all] [dry_run] [sha]}; want=${2:-all}; dry=${3:-false}
sha=${4:-$(git -C "$REPO" rev-parse HEAD)}
if [ "$want" = all ] || [ "$event" = push ]; then
  mapfile -t stacks < <(ls "$REPO/stacks")
else
  stacks=("$want")
fi
out=()
for s in "${stacks[@]}"; do
  line=$(awk -v s="$s" '$1==s && $0 !~ /^#/' "$DEPLOY_DIR_SELF/targets")
  [ -n "$line" ] || continue
  read -r _ host _ enabled <<<"$line"
  [ "$host" = "$HOMELAB_HOST" ] || continue
  if [ "$event" = push ]; then
    [ "$enabled" = yes ] || continue
    if stack_unchanged "$s" "$sha"; then
      log "$s: unchanged since $(head -c 7 "$DEPLOY_BASE/$s/.deployed") -- skipped"
      continue
    fi
  elif [ "$enabled" != yes ] && [ "$dry" != true ]; then
    continue
  fi
  log "$s: deploy on $host"
  out+=("{\"stack\":\"$s\",\"host\":\"$host\"}")
done
echo "items=$(IFS=,; echo "${out[*]}")"
