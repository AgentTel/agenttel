# Postgres for AgentTel: the official Alpine image plus pgvector, shipped for
# extensions; AgentTel itself doesn't use it. No TimescaleDB: telemetry
# lives in ClickHouse.
#
# Alpine (musl), like the timescale/timescaledb image it replaces, so a volume that
# image created keeps its text sort order: under glibc, en_US.utf8 sorts differently
# and existing text indexes would be wrong. pgvector matches that image's 0.8.1.
FROM postgres:16.13-alpine

ARG PGVECTOR_VERSION=0.8.1

RUN apk add --no-cache --virtual .pgvector-build git build-base \
    && git clone --depth 1 --branch "v${PGVECTOR_VERSION}" https://github.com/pgvector/pgvector.git /tmp/pgvector \
    && make -C /tmp/pgvector OPTFLAGS="" with_llvm=no \
    && make -C /tmp/pgvector install with_llvm=no \
    && rm -rf /tmp/pgvector \
    && apk del .pgvector-build
