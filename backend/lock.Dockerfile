# Compiles requirements.in and requirements-dev.in to the locks requirements.txt and
# requirements-dev.txt: every package pinned, with the hashes of its files on PyPI, for Python
# 3.12 on Linux, macOS and Windows on any CPU. From the repository root:
#
#   docker build --no-cache -f backend/lock.Dockerfile -o backend backend
#
# --no-cache makes each run ask PyPI: from the build cache, a run with the same files and build
# args would give the last run's versions. A version already in a lock stays while it still fits.
# To move packages on, add --build-arg UPGRADE="--upgrade-package fastapi" (repeat
# --upgrade-package for more), or --build-arg UPGRADE=--upgrade for all of them.
#
# CI installs both locks together and tests what they pin, and some test tools hold runtime
# packages back (pytest-httpx takes one minor version of httpx). So the versions come from one
# resolution of both lists, the only step that upgrades, and each lock starts from them.
FROM python:3.12-slim AS lock
COPY --from=ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 /uv /usr/local/bin/uv
WORKDIR /lock
COPY requirements.in requirements-dev.in requirements.txt requirements-dev.txt ./
ARG UPGRADE=""
ENV UV_CUSTOM_COMPILE_COMMAND="docker build --no-cache -f backend/lock.Dockerfile -o backend backend"
RUN cat requirements.txt requirements-dev.txt > both.txt \
    && uv pip compile --quiet --universal --python-version 3.12 $UPGRADE \
        requirements.in requirements-dev.in -o both.txt \
    && cp both.txt requirements.txt \
    && uv pip compile --quiet --universal --python-version 3.12 --generate-hashes \
        requirements.in -o requirements.txt \
    && cp both.txt requirements-dev.txt \
    && uv pip compile --quiet --universal --python-version 3.12 --generate-hashes \
        requirements-dev.in -c requirements.txt -o requirements-dev.txt

FROM scratch
COPY --from=lock /lock/requirements.txt /lock/requirements-dev.txt /
