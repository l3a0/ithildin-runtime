#!/usr/bin/env bash
#
# Run a `docker build`, and run it once more with the Dockerfile's base taken from Google's
# copy when Amazon's public registry refuses this runner, for #946.
#
# Amazon allows 500 GB a month to pulls with no login and counts it by the caller's address,
# so waiting on a refused runner is not expected to help. Google's mirror.gcr.io serves the
# same official images with no login. The Dockerfile's digest goes with the request, and
# Docker checks what it pulls against that digest, so the copy cannot change what is built.
#
# Only a 429 from Amazon's registry does this. Any other failure ends the build at once, a
# 429 from another host among them, and so does a failure of the second build. The first
# build is the command as given, with nothing asked beforehand, because the registry can
# also refuse a second request within a second.
#
# Usage, from the repository's root: scripts/base_fallback.sh docker build ARGS...

set -euo pipefail

if [ "${1:-} ${2:-}" != "docker build" ]; then
  echo "::error::usage: base_fallback.sh docker build ARGS..." >&2
  exit 2
fi
shift 2

amazon=public.ecr.aws/docker/library/
google=mirror.gcr.io/library/
base=$(sed -nE "s#^FROM (${amazon}[^ ]+@sha256:[0-9a-f]{64}) AS .*#\1#p" Dockerfile)
if [ -z "$base" ] || [ "$(printf '%s\n' "$base" | wc -l)" -ne 1 ]; then
  echo "::error::Dockerfile must hold exactly one FROM line naming a $amazon image by digest" >&2
  exit 1
fi

log=$(mktemp)
trap 'rm -f "$log"' EXIT
docker build "$@" 2>&1 | tee "$log" && exit 0
grep -qE 'https://public\.ecr\.aws/[^ ]*: 429 ' "$log" || exit 1

echo "::warning::Amazon's public registry refused this runner, so the base comes from $google"
docker build --build-context "$base=docker-image://$google${base#"$amazon"}" "$@"
