#!/usr/bin/env bash
# Install Ubuntu packages on a CI machine, and try again when a package list did not arrive.
# A runner that reaches no Ubuntu mirror ends `apt-get update` with success and an empty list.
set -euo pipefail

for attempt in 1 2 3 4 5; do
  if sudo apt-get update && sudo apt-get install -y "$@"; then
    exit 0
  fi
  echo "apt attempt ${attempt} of 5 failed"
  sleep $((attempt * 15))
done
exit 1
