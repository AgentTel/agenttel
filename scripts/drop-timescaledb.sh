#!/usr/bin/env bash
# Prepare a Postgres volume created by the old timescale/timescaledb image for the
# plain image in deploy/postgres (#118). Run it once, on the OLD stack while it's up,
# after a backup. Telemetry moved to ClickHouse, so TimescaleDB holds nothing.
#
#   1. back up (the postgres-backup service, or pg_dump)
#   2. scripts/drop-timescaledb.sh <postgres container>      e.g. agenttel-postgres-1
#        - refuses if any hypertable or continuous aggregate exists
#        - records each table's exact row count in drop-timescaledb-counts-<time>.txt
#        - stops the stack's backend, ingest and traffic-generator (nothing writes meanwhile;
#          30 s to shut down, so ingest writes its last usage counts)
#        - DROP EXTENSION timescaledb (no CASCADE) and removes it from shared_preload_libraries
#        - stops postgres
#   3. update the checkout and `docker compose up -d --build` (builds deploy/postgres)
#   4. scripts/drop-timescaledb.sh --verify <postgres container> <counts file>
#        - no table lost rows, and no timescaledb extension. Tables may have grown: by
#          then the new release has started and written (audit entries, health scores).
#
# The new image is Alpine (musl) like the old one, so text indexes keep their order.
set -euo pipefail

usage() {
    echo "usage: $0 <postgres container>" >&2
    echo "       $0 --verify <postgres container> <counts file>" >&2
    exit 2
}

psql_in() {  # psql_in <container> <sql>: one value per line, no headers
    docker exec "$1" sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "${POSTGRES_DB:-$POSTGRES_USER}" -Atc "$0"' "$2"
}

row_counts() {  # every table in public, with its exact row count
    local container=$1 table
    for table in $(psql_in "$container" "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1"); do
        echo "$table $(psql_in "$container" "SELECT count(*) FROM public.\"$table\"")"
    done
}

if [[ "${1:-}" == "--verify" ]]; then
    [[ $# -eq 3 ]] || usage
    container=$2
    counts=$3
    if [[ -n "$(psql_in "$container" "SELECT 1 FROM pg_extension WHERE extname = 'timescaledb'")" ]]; then
        echo "FAIL: the timescaledb extension is still installed" >&2
        exit 1
    fi
    # Compare the tables that existed before (the new release may add tables at startup).
    # A table that lost rows or is gone fails; one that grew is the new release writing.
    now=$(row_counts "$container")
    failed=0
    grew=0
    while read -r table before; do
        after=$(awk -v t="$table" '$1 == t { print $2 }' <<< "$now")
        if [[ -z "$after" || "$after" -lt "$before" ]]; then
            echo "  $table: $before rows before, ${after:-no table} now" >&2
            failed=1
        elif [[ "$after" -gt "$before" ]]; then
            grew=$((grew + 1))
        fi
    done < "$counts"
    if [[ $failed -ne 0 ]]; then
        echo "FAIL: rows are missing" >&2
        exit 1
    fi
    echo "OK: no rows lost in $(wc -l < "$counts" | tr -d ' ') tables ($grew grew since), no timescaledb"
    exit 0
fi

[[ $# -eq 1 ]] || usage
container=$1

if [[ -z "$(psql_in "$container" "SELECT 1 FROM pg_extension WHERE extname = 'timescaledb'")" ]]; then
    echo "No timescaledb extension in $container: nothing to do."
    exit 0
fi

hypertables=$(psql_in "$container" "SELECT count(*) FROM timescaledb_information.hypertables")
aggregates=$(psql_in "$container" "SELECT count(*) FROM timescaledb_information.continuous_aggregates")
if [[ "$hypertables" != "0" || "$aggregates" != "0" ]]; then
    echo "Refusing: $hypertables hypertable(s) and $aggregates continuous aggregate(s) exist." >&2
    echo "Their data would need moving to plain tables first; ask before going further." >&2
    exit 1
fi

project=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$container")
for service in backend ingest traffic-generator; do
    ids=$(docker ps -q --filter "label=com.docker.compose.project=$project" --filter "label=com.docker.compose.service=$service")
    if [[ -n "$ids" ]]; then
        echo "Stopping $service ($project) so nothing writes meanwhile"
        docker stop -t 30 $ids > /dev/null
    fi
done

counts="drop-timescaledb-counts-$(date -u +%Y%m%dT%H%M%SZ).txt"
row_counts "$container" > "$counts"
echo "Row counts of $(wc -l < "$counts" | tr -d ' ') tables saved to $counts"

psql_in "$container" "DROP EXTENSION timescaledb" > /dev/null
psql_in "$container" "ALTER SYSTEM RESET shared_preload_libraries" > /dev/null
# timescaledb-tune wrote the preload into postgresql.conf at init; comment it out.
docker exec "$container" sh -c \
    'sed -i.before-118 "s/^\(shared_preload_libraries.*timescaledb.*\)$/# \1  # removed by drop-timescaledb.sh (#118)/" "$PGDATA/postgresql.conf"'
echo "Dropped the timescaledb extension and its preload setting"

docker stop "$container" > /dev/null
echo "Stopped $container."
echo
echo "Next: update the checkout, then 'docker compose up -d --build' (it builds deploy/postgres),"
echo "then: $0 --verify $container $counts"
