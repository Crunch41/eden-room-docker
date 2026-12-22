#!/usr/bin/env bash
# Run a command, and again after a pause when it fails. For steps that talk to
# a registry or another server: one refused request must not fail the build.
#
#   scripts/retry.sh <command> [argument...]
#
# RETRY_WAITS: seconds before each new attempt (default: "5 20 60").
set -uo pipefail
[ $# -gt 0 ] || { sed -n '2,7p' "$0"; exit 2; }

for wait in ${RETRY_WAITS-5 20 60} ""; do
  "$@" && exit 0
  status=$?
  [ -n "$wait" ] || exit "$status"
  echo "$1 failed (exit $status); trying again in $wait s" >&2
  sleep "$wait"
done
