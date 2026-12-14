#!/bin/sh
# PostgreSQL backup script.
#
# Runs inside the postgres-backup container. Connects to the main postgres
# service over the docker network and dumps the full database to
# /backups/agenttel-YYYYMMDD-HHMMSS.sql.gz, keeping RETENTION_DAYS of them.
#
#   backup.sh                 back up now
#   backup.sh --if-due        back up only if the newest good backup of this
#                             database is older than BACKUP_MAX_AGE_HOURS (cron
#                             runs this hourly, so a night missed while the
#                             machine slept is caught up as soon as it wakes)
#
# A backup counts only when it is complete: pg_dump must succeed (pipefail),
# the gzip must be intact, and the dump must end with pg_dump's
# "dump complete" marker. Anything less is deleted and the script exits 1,
# so a failed backup is never mistaken for a good one. A dump with no tables
# isn't kept either (the backend creates them on its first start), and
# --if-due doesn't count one that an older release kept.
#
# Each dump's first line names the database it is of: Postgres's system
# identifier, which initdb sets once when it creates the data folder, as an
# SQL comment that a restore skips. A new install has a new one, so --if-due
# counts only this database's dumps, and a new install in a folder that still
# holds an older install's dumps takes its own first backup. A dump that an
# older release wrote has no such line and doesn't count either. Retention
# treats every dump alike, whichever database it is of.
#
# Restore (from the clone, with the backend and ingest stopped; README.md's
# "Back up, restore, upgrade" has every step):
#   gzip -t backups/agenttel-YYYYMMDD-HHMMSS.sql.gz && \
#   gunzip -c backups/agenttel-YYYYMMDD-HHMMSS.sql.gz | \
#     docker compose exec -T postgres psql -v ON_ERROR_STOP=1 --single-transaction \
#       -U agenttel -d agenttel
#
# gzip -t stops on a dump that is cut short or missing. ON_ERROR_STOP and
# --single-transaction make the restore all or nothing: if a statement fails,
# psql exits non-zero and the database is left as it was.
#
# The dump drops the drop guard's event trigger before its tables and creates
# it again at the end (deploy/postgres-init/10-block-destructive-ddl.sql), so a
# restore needs no agenttel.allow_destructive.

set -eu
# busybox ash and bash both support pipefail: a failing pg_dump fails the pipe.
set -o pipefail
# A dump holds the JWT secret: everything this writes is for its owner only.
umask 077

BACKUP_DIR="${BACKUP_DIR:-/backups}"
RETENTION_DAYS="${RETENTION_DAYS:-7}"
BACKUP_MAX_AGE_HOURS="${BACKUP_MAX_AGE_HOURS:-24}"
PGHOST="${PGHOST:-postgres}"
PGUSER="${PGUSER:-agenttel}"
PGDATABASE="${PGDATABASE:-agenttel}"
READY_TIMEOUT_SECONDS="${READY_TIMEOUT_SECONDS:-120}"
export PGHOST PGUSER PGDATABASE

# Read on every run, as compose keeps the password in a file (deploy/secrets/init.sh).
if [ -n "${PGPASSWORD_FILE:-}" ]; then
    PGPASSWORD="$(cat "$PGPASSWORD_FILE")"
    export PGPASSWORD
fi

log() { echo "[$(date -Iseconds)] $*"; }

backups() {
    find "$BACKUP_DIR" -maxdepth 1 -name 'agenttel-*.sql.gz'
}

# The folder is 0700 and each dump 0600, given to whoever owns the folder: on a
# Linux host, the account that owns ./backups reads its dumps without sudo, and
# no other account can. Giving a file away needs root, so run as anyone else
# (or on a mount that refuses it) a dump stays its writer's, still 0600. A
# mount that refuses chmod (vfat, or CIFS without unix permissions) sets the
# modes itself: the run logs a warning for each chmod it refuses, and still
# keeps the backup.
mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR" || log "WARNING: couldn't make $BACKUP_DIR readable by its owner only"
OWNER="$(ls -nd "$BACKUP_DIR" | awk '{print $3 ":" $4}')"  # user:group, numeric, on busybox, GNU and BSD alike

make_private() { # file
    chmod 600 "$1" || return 1
    chown "$OWNER" "$1" 2>/dev/null || true
}

# Dumps an older release wrote were readable by every account on the machine.
backups | while IFS= read -r f; do
    make_private "$f" || log "WARNING: couldn't make $f readable by its owner only"
done

# pg_dump writes a CREATE TABLE for each table, so a dump with none is of a
# database the backend hasn't set up yet. grep stops at the first match, and
# gunzip may then end on a broken pipe: that isn't a failure here.
has_tables() { # file
    { gunzip -c "$1" 2>/dev/null || true; } | grep -qE '^CREATE (UNLOGGED )?TABLE '
}

first_line() { # file
    { gunzip -c "$1" 2>/dev/null || true; } | head -n 1
}

# With no system identifier (MARK empty), every dump counts as this database's.
is_this_databases() { # file
    [ -z "$MARK" ] || [ "$(first_line "$1")" = "$MARK" ]
}

newest_with_tables() {
    backups | sort -r | while IFS= read -r f; do
        if is_this_databases "$f" && has_tables "$f"; then
            echo "$f"
            break
        fi
    done
}

# Wait for postgres to accept connections (startup, or a database restart).
waited=0
until pg_isready --quiet; do
    if [ "$waited" -ge "$READY_TIMEOUT_SECONDS" ]; then
        log "ERROR: postgres at $PGHOST not ready after ${READY_TIMEOUT_SECONDS}s; no backup taken"
        exit 1
    fi
    sleep 2
    waited=$((waited + 2))
done

SYSTEM_ID="$(psql -XAtq -c 'SELECT system_identifier FROM pg_control_system()')" || SYSTEM_ID=""
# A signed bigint whose top 32 bits are initdb's Unix time: from 2038-01-19 on,
# psql prints a new data folder's with a minus sign.
case "${SYSTEM_ID#-}" in
    '' | *[!0-9]*)
        MARK=""
        log "WARNING: couldn't read the database's system identifier; the hourly check counts every dump with tables"
        ;;
    *) MARK="-- Database system identifier: $SYSTEM_ID" ;;
esac

if [ "${1:-}" = "--if-due" ]; then
    NEWEST="$(newest_with_tables)"
    # find prints the file only if it was modified within the max age.
    if [ -n "$NEWEST" ] && [ -n "$(find "$NEWEST" -mmin "-$((BACKUP_MAX_AGE_HOURS * 60))")" ]; then
        log "Newest backup of this database with tables is under ${BACKUP_MAX_AGE_HOURS}h old ($NEWEST): not backing up"
        exit 0
    fi
    log "Newest backup of this database with tables is older than ${BACKUP_MAX_AGE_HOURS}h (or there is none): backing up"
fi

TIMESTAMP="$(date +%Y%m%d-%H%M%S)"
OUTPUT="$BACKUP_DIR/agenttel-$TIMESTAMP.sql.gz"
TMP="$OUTPUT.tmp"
trap 'rm -f "$TMP"' EXIT

log "Starting backup -> $OUTPUT"

# pg_dump options:
#   --clean / --if-exists  : restore drops existing objects first (idempotent)
#   --no-owner / --no-acl  : portable across environments (no owner-specific GRANTs)
#   --format=plain         : plain SQL, easy to inspect / patch / partially restore
# The group's status is pg_dump's, so pipefail still fails on a failed dump.
if ! {
    if [ -n "$MARK" ]; then echo "$MARK"; fi
    pg_dump --clean --if-exists --no-owner --no-acl --format=plain "$PGDATABASE"
} | gzip -9 > "$TMP"; then
    log "ERROR: pg_dump failed; no backup taken"
    exit 1
fi

# Verify before keeping it: an intact gzip that ends with pg_dump's marker.
if ! gzip -t "$TMP" 2>/dev/null; then
    log "ERROR: backup file is not a valid gzip; discarded"
    exit 1
fi
if ! gunzip -c "$TMP" | tail -n 5 | grep -q 'PostgreSQL database dump complete'; then
    log "ERROR: dump is incomplete (no 'dump complete' marker); discarded"
    exit 1
fi
if ! has_tables "$TMP"; then
    log "No backup taken: the database has no tables yet (the backend creates them on its first start)"
    exit 1
fi

# Atomic move to the final name only after it has been verified.
make_private "$TMP" || log "WARNING: couldn't make $OUTPUT readable by its owner only"
mv "$TMP" "$OUTPUT"
SIZE_KB=$(du -k "$OUTPUT" | awk '{print $1}')
log "Backup complete and verified: $OUTPUT (${SIZE_KB} KB)"

# Retention: remove backups older than $RETENTION_DAYS, but never the newest one.
# Counted in minutes: find's -mtime +7 matches only from 8 days old.
log "Pruning backups older than $RETENTION_DAYS days"
find "$BACKUP_DIR" -maxdepth 1 -name 'agenttel-*.sql.gz' -mmin "+$((RETENTION_DAYS * 24 * 60))" ! -path "$OUTPUT" -delete
REMAINING=$(backups | wc -l)
log "$REMAINING backup file(s) retained"
