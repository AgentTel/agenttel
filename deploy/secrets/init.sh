#!/bin/sh
# Settles the Postgres, Redis and ClickHouse passwords before those stores start.
#
# Runs as the secrets-init service on every `docker compose up`, then exits. Each password
# ends up in /secrets/<store>/password, on a volume only the services that need it mount.
# For each store, the first of these that applies:
#
#   1. Set in .env or the environment: that value.
#   2. Already on file: kept, so restarts and recreated containers get the same one.
#   3. Data in the store's volume but nothing on file: an install from before this step,
#      on the old shared default. It keeps that, as Postgres holds its password in its data
#      and a new one would lock the backend out. A password volume that was lost looks the
#      same from here, so the warning says both.
#   4. Otherwise a new random one.
#
# Never prints a password.

set -eu

SECRETS_DIR="${SECRETS_DIR:-/secrets}"
STORES_DIR="${STORES_DIR:-/stores}"
# The backend and ingest run as non-root and read through this group (group_add in
# docker-compose.yml). The stores read as root, before they drop to their own user.
READER_GID=7100

log() { echo "secrets-init: $*"; }

settle() {
    store=$1 variable=$2 given=$3 old_default=$4
    dir="$SECRETS_DIR/$store"
    file="$dir/password"

    if [ -n "$given" ]; then
        value=$given
        log "$store: using $variable from .env or the environment"
    elif [ -s "$file" ]; then
        value=$(cat "$file")
        log "$store: keeping the password on file"
    elif [ -n "$(ls -A "$STORES_DIR/$store")" ]; then
        value=$old_default
    else
        value=$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')
        log "$store: generated a password"
    fi

    if [ "$value" = "$old_default" ]; then
        log "WARNING: $store is on the old shared default password: its volume has data with no" \
            "password on file, so it's an install from before passwords were generated, or one that" \
            "lost its password volume. See \"Store passwords\" in SECURITY.md."
    fi

    chown "0:$READER_GID" "$dir"
    chmod 750 "$dir"
    (umask 077 && printf '%s' "$value" > "$file.tmp")
    chown "0:$READER_GID" "$file.tmp"
    chmod 440 "$file.tmp"
    mv "$file.tmp" "$file"
}

settle postgres POSTGRES_PASSWORD "${POSTGRES_PASSWORD:-}" agenttel_dev
settle redis REDIS_PASSWORD "${REDIS_PASSWORD:-}" agenttel_redis_dev
settle clickhouse CLICKHOUSE_PASSWORD "${CLICKHOUSE_PASSWORD:-}" agenttel_clickhouse_dev
