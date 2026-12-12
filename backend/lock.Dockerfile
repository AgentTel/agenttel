# Compiles requirements.in and requirements-dev.in to the locks requirements.txt and
# requirements-dev.txt: every package pinned, with the hashes of its files on PyPI, for Python
# 3.12 on Linux, macOS and Windows on any CPU. From the repository root:
#
#   docker build -f backend/lock.Dockerfile -o backend backend
#
# A version already in a lock stays while it still fits. To move packages on, add
# --build-arg UPGRADE="--upgrade-package fastapi" (repeat --upgrade-package for more), or
# --build-arg UPGRADE=--upgrade for all of them.
FROM python:3.12-slim AS lock
COPY --from=ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 /uv /usr/local/bin/uv
WORKDIR /lock
COPY requirements.in requirements-dev.in requirements.txt requirements-dev.txt ./
ARG UPGRADE=""
ENV UV_CUSTOM_COMPILE_COMMAND="docker build -f backend/lock.Dockerfile -o backend backend"
RUN uv pip compile --quiet --universal --python-version 3.12 --generate-hashes $UPGRADE \
        requirements.in -o requirements.txt \
    && uv pip compile --quiet --universal --python-version 3.12 --generate-hashes $UPGRADE \
        requirements-dev.in -c requirements.txt -o requirements-dev.txt

FROM scratch
COPY --from=lock /lock/requirements.txt /lock/requirements-dev.txt /
