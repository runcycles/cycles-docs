#!/bin/sh
# Reproduce the slow-receiver webhook dispatch benchmark from
# https://runcycles.io/blog/one-slow-webhook-receiver-stalled-every-tenant
#
# Needs Docker with Compose v2.17+, and compose.yaml plus dispatch.py in this
# directory. On Windows, run it from Git Bash or WSL. The worker images are
# linux/amd64; ARM hosts run them under emulation, which changes timings.
#
#   sh run-benchmark.sh                 # the four published deployments, about 20 minutes
#   sh run-benchmark.sh 0.1.25.32 2 16  # one deployment: release, workers, tenants
#   LOAD_COUNT=160 sh run-benchmark.sh  # shorter trials (8 s of input instead of 60 s)
#
# Each measured trial is appended to my-results.jsonl (override with OUT=...)
# in the same format as the published results, labelled with events_image and
# workers. A deployment fails on a missing, duplicated or out-of-order delivery,
# and the script exits non-zero if any deployment fails or records are missing.
set -eu
cd "$(dirname "$0")"

LOAD_COUNT=${LOAD_COUNT:-1200}
LOAD_REPEATS=${LOAD_REPEATS:-2}
export LOAD_COUNT LOAD_REPEATS
OUT=${OUT:-my-results.jsonl}
RUN_ID="$(date +%Y%m%d%H%M%S)-$$"
active=""
child=""

cleanup() {
  if [ -n "$child" ]; then
    kill "$child" 2> /dev/null || true
    child=""
  fi
  if [ -n "$active" ]; then
    docker compose -p "$active" -f compose.yaml down --volumes > /dev/null 2>&1 ||
      echo "   warning: cleanup of Compose project $active failed" >&2
    active=""
  fi
}
trap cleanup EXIT
trap 'cleanup; exit 130' INT HUP TERM

positive_int() {
  case $1 in ''|0*|*[!0-9]*) return 1 ;; esac
}

run() {
  release=$1 workers=$2 tenants=$3
  case $release in ''|*[!0-9.]*) echo "invalid release: $release" >&2; return 2 ;; esac
  positive_int "$workers" || { echo "invalid worker count: $workers" >&2; return 2; }
  positive_int "$tenants" || { echo "invalid tenant count: $tenants" >&2; return 2; }

  project="cycles-dispatch-$(echo "$release" | tr -d .)-w$workers-t$tenants-$RUN_ID"
  log="$project.log"
  staged="$project.jsonl"
  echo "== $release, $workers worker(s), $tenants tenants, $LOAD_COUNT deliveries per trial" >&2
  active=$project
  status=0
  # Run Compose in the background so an interrupt reaches the trap immediately.
  EVENTS_IMAGE="ghcr.io/runcycles/cycles-server-events:$release" LOAD_TENANTS=$tenants \
    docker compose -p "$project" -f compose.yaml up --build --scale "worker=$workers" \
      --attach load --exit-code-from load > "$log" 2>&1 &
  child=$!
  wait "$child" || status=$?
  child=""
  cleanup
  if [ "$status" -ne 0 ]; then
    echo "   failed with exit code $status; see $log" >&2
    return 1
  fi

  # Keep measured trial records only, labelled with the deployment.
  awk -v release="$release" -v workers="$workers" '
    {
      start = index($0, "{\"trial\": ")
      if (start == 0) next
      record = substr($0, start)
      if (index(record, "\"trial\": \"warmup\"")) next
      print "{\"events_image\": \"" release "\", \"workers\": " workers ", " substr(record, 2)
    }' "$log" > "$staged"

  expected=$((LOAD_REPEATS * 2))
  found=$(wc -l < "$staged" | tr -d ' ')
  if [ "$found" -ne "$expected" ]; then
    echo "   expected $expected measured trials but found $found; see $log" >&2
    return 1
  fi
  if ! cat "$staged" >> "$OUT"; then
    echo "   could not append results to $OUT" >&2
    return 1
  fi
  rm -f "$staged"
  sed -n 's/.*"trial": "\([^"]*\)".*"healthy_p95_ms": \([0-9.]*\).*"drain_after_input_s": \([0-9.]*\).*/   \1: healthy p95 \2 ms, drain \3 s/p' \
    "$OUT" | tail -n "$expected" >&2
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
