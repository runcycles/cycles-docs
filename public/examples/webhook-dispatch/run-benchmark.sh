#!/bin/sh
# Reproduce the slow-receiver webhook dispatch benchmark from
# https://runcycles.io/blog/one-slow-webhook-receiver-stalled-every-tenant
#
# Needs Docker with Compose v2.17+, and compose.yaml plus dispatch.py in this
# directory. On Windows, run it from Git Bash or WSL.
#
#   sh run-benchmark.sh                 # the four published configurations, about 20 minutes
#   sh run-benchmark.sh 0.1.25.32 2 16  # one configuration: release, workers, tenants
#   LOAD_COUNT=160 sh run-benchmark.sh  # shorter trials (8 s of input instead of 60 s)
#
# Each measured trial is appended to my-results.jsonl in the same format as the
# published results, labelled with events_image and workers. Every run fails
# on a missing, duplicated or out-of-order delivery.
set -eu
cd "$(dirname "$0")"

LOAD_COUNT=${LOAD_COUNT:-1200}
export LOAD_COUNT
OUT=${OUT:-my-results.jsonl}

run() {
  release=$1 workers=$2 tenants=$3
  project="cycles-dispatch-$(echo "$release" | tr -d .)-w$workers-t$tenants"
  log="$project.log"
  echo "== $release, $workers worker(s), $tenants tenants, $LOAD_COUNT deliveries per trial" >&2
  status=0
  EVENTS_IMAGE="ghcr.io/runcycles/cycles-server-events:$release" LOAD_TENANTS=$tenants \
    docker compose -p "$project" -f compose.yaml up --build --scale "worker=$workers" \
      --attach load --exit-code-from load > "$log" 2>&1 || status=$?
  docker compose -p "$project" -f compose.yaml down --volumes > /dev/null 2>&1 || true
  if [ "$status" -ne 0 ]; then
    echo "   failed with exit code $status; see $log" >&2
    return "$status"
  fi
  grep -o '{"trial".*}' "$log" | grep -v '"trial": "warmup"' |
    sed "s/^{/{\"events_image\": \"$release\", \"workers\": $workers, /" | tee -a "$OUT" |
    sed -n 's/.*"trial": "\([^"]*\)".*"healthy_p95_ms": \([0-9.]*\).*"drain_after_input_s": \([0-9.]*\).*/   \1: healthy p95 \2 ms, drain \3 s/p' >&2
}

if [ "$#" -eq 3 ]; then
  run "$1" "$2" "$3"
elif [ "$#" -eq 0 ]; then
  run 0.1.25.27 1 8
  run 0.1.25.32 1 8
  run 0.1.25.32 2 16
  run 0.1.25.27 2 16
else
  echo "usage: sh run-benchmark.sh [release workers tenants]" >&2
  exit 2
fi
echo "Results appended to $OUT" >&2
