# The runtime's one image. Every component runs as its own container from it, as
# docs/architecture/07-deployment.md's "Rule 10: the release is one container image" says.
#
# It is built for linux/arm64, because shadow's VM is a t4g.large, which is Graviton,
# and CI builds and tests it on GitHub's ubuntu-26.04-arm runner. Its base is Ubuntu
# 26.04, the VM's own release, so its `journalctl` is the same systemd 259 that writes
# the host's journal, which the forwarder reads from a read-only mount.
#
# .ubuntu-version names that release once. tests/test_ubuntu_release.py fails when the
# `runtime` stage's base below, the runner of a job this repository's workflows define,
# or this header, image.yml's or 07-deployment.md's text names another release, and
# scripts/image_check.py fails an image whose release or systemd major differs from it.
# So a move to another release starts with that file, and these checks name everything
# else here it must change. The VM's image, in infra/modules/vm/vm_image.tf, is baked only
# from Canonical's machine image of that release, and its launch template refuses another.
#
# Its Python is the exact release .python-version pins, the release the runner jobs in
# ci.yml run the suite on, which image.yml passes in as PYTHON_VERSION. The build of it is
# the one this uv picks for arm64. Every workflow job that runs uv copies it out of this
# same image with scripts/install_uv.sh, so ci.yml's `test`, `replication` and `slow-data`
# jobs, on arm64, run that same build.
#
# It installs every Python package from a wheel. scripts/image_wheels.py builds the
# three that have none on PyPI, in a job that holds no token, and writes the hashed
# lists below into dist/image. That folder is the whole build context, which
# .dockerignore says, and it is mounted for the install rather than copied, so no wheel
# or list lands in a layer. uv is mounted the same way, so the image holds no installer.
#
# The image also carries the release's layer: each container's unit and the code root runs for
# it, which the VM's pin step installs on an environment that runs it, as
# docs/architecture/07-deployment.md's "What shipping the host's files in the image must hold"
# says. The `layer` stage writes it with the installed package's own runtime/units.py, so the
# layer is what the image's own code writes, and the build context stays dist/image alone.
# The `runtime` stage copies that one folder in from the stage, never from the context.
#
# Two targets. `runtime` is what the VM runs and what the publishing workflow pushes.
# `test` adds the dev group and git, for the `aws` suite that .github/workflows/publish.yml
# runs inside it against a checkout mounted at run time.
#
# The Ubuntu base is Docker's official image, pulled from Amazon's public copy of those
# images, which asks for no login. Docker Hub, where `FROM ubuntu` pulls from, refused
# GitHub's runners on 2026-12-16 (#792). tests/test_docker_hub.py fails when a base
# here, or an image a workflow or a script names, comes from Docker Hub. When Amazon's
# registry refuses a runner, scripts/base_fallback.sh takes the same digest from Google's
# copy, so this file names one base either way (#946).
#
# Both bases are pinned by digest. Dependabot's `docker` entry in .github/dependabot.yml
# proposes each new one, and .github/workflows/rescan.yml rescans the published image
# every day.
#
# Stand-in for a compromised build, for the recovery drill on shadow of #741. This comment
# changes nothing the image does. A revert of its pull request removes it the same day.

FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv

FROM public.ecr.aws/docker/library/ubuntu:26.04@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd AS installed

# ca-certificates for TLS to AWS and the push service, and systemd for `journalctl`
# alone. No unit runs inside a container. systemd 256 and later load zstd only when a
# journal needs it, and the host writes its journal in zstd. The Ubuntu 26.04 base holds
# libzstd1 already, and naming it keeps it if a later base digest drops it, which no
# build step would notice.
#
# The upgrade takes each fix Ubuntu has published for the base's own packages, which the
# base's digest holds back until Docker's next one. `--error-on=any` fails the build when
# any list does not arrive. Without it a build that missed the security list to a network
# error can pass, and ship without that list's fixes.
#
# /usr/bin/pebble is a service manager Canonical puts in the base. No package owns it, so
# no upgrade reaches it, and nothing here runs it. scripts/image_check.py fails an image
# that has it on PATH.
RUN apt-get update --error-on=any \
    && apt-get upgrade --yes \
    && apt-get install --yes --no-install-recommends ca-certificates libzstd1 systemd \
    && rm -rf /var/lib/apt/lists/* \
    && rm -f /usr/bin/pebble

ENV UV_PYTHON_INSTALL_DIR=/opt/python \
    PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# uv checks the interpreter it downloads against the SHA-256 its own release carries, and
# the build fails on an empty version rather than taking whatever 3.12 is newest.
ARG PYTHON_VERSION

# `--no-build` refuses any package that has no wheel, so no package's build code runs.
# `--require-hashes` refuses any file whose SHA-256 differs from the list's. The lists
# hold every package, so `--no-deps` installs exactly them. Without it the project's own
# metadata, which names marketlake by its git URL, would send the resolver to git.
# `uv pip check` then fails the build on a dependency the lists left out.
RUN --mount=from=uv,source=/uv,target=/usr/local/bin/uv \
    --mount=type=bind,source=dist/image,target=/wheels \
    test -n "$PYTHON_VERSION" \
    && uv python install --no-cache "$PYTHON_VERSION" \
    && uv venv --managed-python --python "$PYTHON_VERSION" /opt/venv \
    && uv pip install --python /opt/venv/bin/python --no-cache --compile-bytecode \
        --no-deps --no-build --require-hashes --requirement /wheels/requirements.txt \
    && uv pip check --python /opt/venv/bin/python

# The release's layer, written by the installed package, with no network and no file of the
# build context. Its folder is runtime/units.py's LAYER.
FROM installed AS layer

RUN python -m ithildinruntime.runtime.units --release /layer

FROM installed AS runtime

# Owned by root and readable by all, as the pin step reads it from a container it creates and
# never starts. scripts/image_check.py fails an image whose layer differs from what its own
# package writes.
COPY --from=layer --chown=0:0 /layer /usr/lib/ithildin-release

# A container runs as its unit's own user, which the unit names. This default only keeps
# a container started without one off root.
USER 65534:65534

FROM runtime AS test

USER root

# The suite reads which files git tracks while it collects, so the test image holds git.
RUN apt-get update \
    && apt-get install --yes --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

RUN --mount=from=uv,source=/uv,target=/usr/local/bin/uv \
    --mount=type=bind,source=dist/image,target=/wheels \
    uv pip install --python /opt/venv/bin/python --no-cache \
        --no-deps --no-build --require-hashes --requirement /wheels/requirements-test.txt \
    && uv pip check --python /opt/venv/bin/python

USER 65534:65534
