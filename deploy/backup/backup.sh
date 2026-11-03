#!/bin/sh
#
#
#
# Restore (from host):
#
# (Note: restore against a live DB requires SET agenttel.allow_destructive='on'
# at the start of the dump if it contains DROPs.)


BACKUP_DIR="${BACKUP_DIR:-/backups}"
RETENTION_DAYS="${RETENTION_DAYS:-7}"
PGHOST="${PGHOST:-postgres}"
PGUSER="${PGUSER:-agenttel}"
PGDATABASE="${PGDATABASE:-agenttel}"

mkdir -p "$BACKUP_DIR"

TIMESTAMP="$(date +%Y%m%d-%H%M%S)"
OUTPUT="$BACKUP_DIR/agenttel-$TIMESTAMP.sql.gz"


# pg_dump options:
#   --clean / --if-exists  : restore drops existing objects first (idempotent)
#   --no-owner / --no-acl  : portable across environments (no owner-specific GRANTs)
#   --format=plain         : plain SQL, easy to inspect / patch / partially restore


SIZE_KB=$(du -k "$OUTPUT" | awk '{print $1}')

