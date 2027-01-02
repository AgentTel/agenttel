#!/usr/bin/env bash
# Records a load step until stopped (TERM or INT), every 10 s, into DIR:
#   scrapes/<t>-backend.prom, scrapes/<t>-ingest.prom   the agenttel_* lines of each /metrics
#   stats.jsonl     {"t": <t>, "stats": <docker stats json>} for each of the project's containers
#   anon.txt        <t> <container> <anon bytes from the container's cgroup memory.stat> (not the generator or the
#                   gateway: their images have no shell)
#   inspect.txt     <t> <container> <State.OOMKilled> <RestartCount>
#   limits.txt      <container> cpus=<NanoCpus>e-9 memory=<bytes>, once for each container seen (0: no limit)
# and when stopped, oom-events.jsonl: the project's oom events from docker events (ingest restarts itself, so
# OOMKilled alone can miss a kill). It never reads container logs.
#
# Usage: record.sh DIR PROJECT   (ports from API_PORT and OTLP_PORT, as compose reads them)
set -euo pipefail

OUT=${1:?usage: record.sh DIR PROJECT}
PROJECT=${2:?usage: record.sh DIR PROJECT}
BACKEND_METRICS="http://127.0.0.1:${API_PORT:-8000}/metrics"
INGEST_METRICS="http://127.0.0.1:${OTLP_PORT:-4318}/metrics"
mkdir -p "$OUT/scrapes"
START=$(date +%s)
STOP=0
trap 'STOP=1' TERM INT

scrape() { # url file: written only when the whole page came, so a missed scrape leaves no file behind
  if curl -sf --max-time 5 "$1" -o "$2.page"; then
    grep -E '^(# (HELP|TYPE) )?agenttel_' "$2.page" > "$2.part" || true
    mv "$2.part" "$2"
  fi
  rm -f "$2.page" "$2.part"
}

while [ "$STOP" = 0 ]; do
  t=$(date +%s)
  scrape "$BACKEND_METRICS" "$OUT/scrapes/$t-backend.prom"
  scrape "$INGEST_METRICS" "$OUT/scrapes/$t-ingest.prom"
  names=$(docker ps --filter "label=com.docker.compose.project=$PROJECT" --format '{{.Names}}' || true)
  if [ -n "$names" ]; then
    # shellcheck disable=SC2086 # one argument per container name
    docker stats --no-stream --format '{{json .}}' $names 2>/dev/null |
      while IFS= read -r line; do printf '{"t":%s,"stats":%s}\n' "$t" "$line"; done >> "$OUT/stats.jsonl" || true
    for c in $names; do
      service=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.service"}}' "$c" 2>/dev/null || true)
      if [ "$service" != loadgen ] && [ "$service" != gateway ]; then
        anon=$(docker exec "$c" cat /sys/fs/cgroup/memory.stat 2>/dev/null | awk '$1 == "anon" {print $2}' || true)
        if [ -n "$anon" ]; then echo "$t $c $anon" >> "$OUT/anon.txt"; fi
      fi
      if ! grep -q "^$c " "$OUT/limits.txt" 2>/dev/null; then
        docker inspect -f '{{.Name}} cpus={{.HostConfig.NanoCpus}}e-9 memory={{.HostConfig.Memory}}' "$c" 2>/dev/null |
          sed 's#^/##' >> "$OUT/limits.txt" || true
      fi
      state=$(docker inspect -f '{{.State.OOMKilled}} {{.RestartCount}}' "$c" 2>/dev/null || true)
      if [ -n "$state" ]; then echo "$t $c $state" >> "$OUT/inspect.txt"; fi
    done
  fi
  # Ten seconds from this sample's start, woken at once by a stop
  left=$((t + 10 - $(date +%s)))
  if [ "$left" -gt 0 ] && [ "$STOP" = 0 ]; then
    sleep "$left" &
    wait $! || true
  fi
done

docker events --since "$START" --until "$(date +%s)" --filter event=oom \
  --filter "label=com.docker.compose.project=$PROJECT" --format '{{json .}}' > "$OUT/oom-events.jsonl" || true
