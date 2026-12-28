#!/usr/bin/env bash
#
# Run a `docker build`, and run it once more with the Dockerfile's base taken from Google's
# copy when Amazon's public registry refuses this runner, for #946.
#
# Amazon allows 500 GB a month to pulls with no login and counts it by the caller's address.
# On 2026-12-28 a refused runner that asked again for 12 minutes was refused every time, so
# this does not wait. Google's mirror.gcr.io serves the same official images with no login.
# The Dockerfile's digest goes with the request, and Docker checks what it pulls against
# that digest, so the copy cannot change what is built.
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

log=$(mktemp)
trap 'rm -f "$log"' EXIT
docker build "$@" 2>&1 | tee "$log" && exit 0
grep -qE 'https://public\.ecr\.aws/[^ ]*: 429 ' "$log" || exit 1

amazon=public.ecr.aws/docker/library/
google=mirror.gcr.io/library/
base=$(sed -nE "s#^FROM (${amazon}[^ ]+@sha256:[0-9a-f]{64}) AS .*#\1#p" Dockerfile)
if [ -z "$base" ] || [ "$(printf '%s\n' "$base" | wc -l)" -ne 1 ]; then
  echo "::error::Dockerfile must hold exactly one FROM line naming a $amazon image by digest" >&2
  exit 1
fi

echo "::warning::Amazon's public registry refused this runner, so the base comes from $google"
if ! docker build --build-context "$base=docker-image://$google${base#"$amazon"}" "$@"; then
  echo "::error::Amazon's public registry refused this runner, and the second build, with its base from Google's copy, failed too. Its own error is above"
  exit 1
fi
