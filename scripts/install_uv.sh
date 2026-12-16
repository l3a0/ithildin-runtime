#!/usr/bin/env bash
#
# Install the uv the Dockerfile builds the image with, for a CI job, for #777.
#
# Every workflow job that runs uv calls this in place of astral-sh/setup-uv, so the suite,
# the wheels the image installs and the promotion all run the uv the image is built with.
# The Dockerfile's `FROM ghcr.io/astral-sh/uv:<version>@sha256:<digest> AS uv` line is the
# one pin, and Dependabot's `docker` entry moves it, so CI follows with no second edit.
# setup-uv could not hold that pin. A release of it carries checksums only for the uv
# versions out when it was cut, and on 2026-12-16 its newest stopped at 0.13.12, so a newer
# uv needs a checksum written into each step by hand.
#
# Docker pulls the image by its digest and checks every layer against it. The digest names
# a list of one image per architecture, and Docker picks the runner's own, which the
# script checks before it copies `uv` and `uvx` into the folder it is given. It then fails
# unless `uv --version` prints the Dockerfile's version. In a GitHub Actions job it adds
# that folder to the job's PATH.
#
# Usage: scripts/install_uv.sh DEST_DIR [DOCKERFILE]

set -euo pipefail

dest=${1:?usage: install_uv.sh DEST_DIR [DOCKERFILE]}
dockerfile=${2:-Dockerfile}

pattern='^FROM ghcr\.io/astral-sh/uv:[0-9]+\.[0-9]+\.[0-9]+@sha256:[0-9a-f]{64} AS uv$'
lines=$(grep -E "$pattern" "$dockerfile" || true)
if [ -z "$lines" ] || [ "$(printf '%s\n' "$lines" | wc -l)" -ne 1 ]; then
  echo "::error::$dockerfile must hold exactly one line matching $pattern" >&2
  exit 1
fi
ref=${lines#FROM }
ref=${ref% AS uv}
version=${ref#ghcr.io/astral-sh/uv:}
version=${version%@*}

case "$(uname -m)" in
  x86_64) want=linux/amd64 ;;
  aarch64 | arm64) want=linux/arm64 ;;
  *)
    echo "::error::no uv image is known for the runner's architecture $(uname -m)" >&2
    exit 1
    ;;
esac

docker pull --quiet "$ref" > /dev/null
got=$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$ref")
if [ "$got" != "$want" ]; then
  echo "::error::$ref resolved to $got on a $want runner" >&2
  exit 1
fi

mkdir -p "$dest"
container=$(docker create "$ref" /uv)
trap 'docker rm "$container" > /dev/null' EXIT
docker cp "$container:/uv" "$dest/uv"
docker cp "$container:/uvx" "$dest/uvx"

printed=$("$dest/uv" --version)
if [ "${printed%% (*}" != "uv $version" ]; then
  echo "::error::$dest/uv prints '$printed', and the Dockerfile names uv $version" >&2
  exit 1
fi
echo "$printed, $got, from $ref"

if [ -n "${GITHUB_PATH:-}" ]; then
  echo "$dest" >> "$GITHUB_PATH"
fi
