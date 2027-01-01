#!/usr/bin/env bash
# One load step on the compose stack: bring up backend and ingest (and a Collector gateway), send a fleet's traces
# for the warm-up and the measured window, record, summarize, take the stack down. See README.md.
#
# Usage: run.sh --out DIR --project NAME [--gateway] [--gateway-sampling P] [--warmup 5m] [--measure 10m]
#               [--keep] [--build] [--dry-run] -- <fleet send flags>
#
# Ports come from the environment (UI_PORT, API_PORT, OTLP_PORT, POSTGRES_PORT, REDIS_PORT) as compose reads them.
# Images: LOADTEST_BACKEND_IMAGE (built from backend/ once if missing, or with --build) and LOADTEST_FLEET_IMAGE
# (built from scripts/loadtest likewise). The stack is taken down (never its volumes) at the end, or at once if the
# step fails or is stopped; --keep leaves a step that ran to its end up.
set -euo pipefail

usage() { sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }

OUT="" PROJECT="" GATEWAY=0 SAMPLING="" WARMUP=5m MEASURE=10m KEEP=0 BUILD=0 DRY=0
while [ $# -gt 0 ]; do
  case $1 in
    --out) OUT=${2:?}; shift 2 ;;
    --project) PROJECT=${2:?}; shift 2 ;;
    --gateway) GATEWAY=1; shift ;;
    --gateway-sampling) SAMPLING=${2:?}; GATEWAY=1; shift 2 ;;
    --warmup) WARMUP=${2:?}; shift 2 ;;
    --measure) MEASURE=${2:?}; shift 2 ;;
    --keep) KEEP=1; shift ;;
    --build) BUILD=1; shift ;;
    --dry-run) DRY=1; shift ;;
    --) shift; break ;;
    -h|--help) usage ;;
    *) echo "run.sh: unknown option $1" >&2; usage ;;
  esac
done
if [ -z "$OUT" ] || [ -z "$PROJECT" ]; then usage; fi
FLEET_FLAGS=("$@")

seconds() { # 90, 90s, 5m, 1h
  case $1 in
    *h) echo $(( ${1%h} * 3600 )) ;;
    *m) echo $(( ${1%m} * 60 )) ;;
    *s) echo "${1%s}" ;;
    *) echo "$1" ;;
  esac
}
WARMUP_S=$(seconds "$WARMUP")
MEASURE_S=$(seconds "$MEASURE")

HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../.." && pwd)
cd "$ROOT"
export LOADTEST_BACKEND_IMAGE=${LOADTEST_BACKEND_IMAGE:-agenttel-loadtest-backend:local}
export LOADTEST_FLEET_IMAGE=${LOADTEST_FLEET_IMAGE:-agenttel-loadtest-fleet:local}
PROFILES=(--profile loadtest)
if [ "$GATEWAY" = 1 ]; then PROFILES+=(--profile gateway); fi
if [ -n "$SAMPLING" ]; then
  export GATEWAY_SAMPLING_PERCENT="$SAMPLING"
  export GATEWAY_PIPELINE="yaml:service::pipelines::traces::processors: [memory_limiter, probabilistic_sampler]"
fi
COMPOSE=(docker compose -f docker-compose.yml -f scripts/loadtest/compose.yml -p "$PROJECT" "${PROFILES[@]}")
API="http://127.0.0.1:${API_PORT:-8000}"
OTLP="http://127.0.0.1:${OTLP_PORT:-4318}"

show() { printf '%q ' "$@"; echo; }
run() { if [ "$DRY" = 1 ]; then show "$@"; else "$@"; fi; }

# --- images, once ---------------------------------------------------------------------------------------------
if [ "$BUILD" = 1 ] || ! docker image inspect "$LOADTEST_BACKEND_IMAGE" >/dev/null 2>&1; then
  run docker build -t "$LOADTEST_BACKEND_IMAGE" backend
fi
if [ "$BUILD" = 1 ] || ! docker image inspect "$LOADTEST_FLEET_IMAGE" >/dev/null 2>&1; then
  run docker build -t "$LOADTEST_FLEET_IMAGE" scripts/loadtest
fi

# --- the stack, taken down however the step ends --------------------------------------------------------------
RECORDER="" SENDER=""
finish() {
  rc=$?
  if [ -n "$SENDER" ]; then kill -TERM "$SENDER" 2>/dev/null || true; wait "$SENDER" 2>/dev/null || true; fi
  if [ -n "$RECORDER" ]; then kill -TERM "$RECORDER" 2>/dev/null || true; wait "$RECORDER" 2>/dev/null || true; fi
  if [ "$rc" != 0 ] || [ "$KEEP" = 0 ]; then run "${COMPOSE[@]}" down --remove-orphans || true; fi
  exit "$rc"
}
trap finish EXIT
trap 'exit 143' TERM INT HUP

run mkdir -p "$OUT"
SERVICES=(backend ingest)
if [ "$GATEWAY" = 1 ]; then SERVICES+=(gateway); fi
run "${COMPOSE[@]}" up -d --wait "${SERVICES[@]}"
for url in "$API/health/ready" "$OTLP/health/ready"; do
  if [ "$DRY" = 1 ]; then show curl -sf "$url"; continue; fi
  ready=0
  for _ in $(seq 1 60); do
    if curl -sf --max-time 5 "$url" >/dev/null; then ready=1; break; fi
    sleep 5
  done
  if [ "$ready" = 0 ]; then echo "run.sh: $url not ready after 5 minutes" >&2; exit 1; fi
done

# --- record, send, mark the measured window -------------------------------------------------------------------
if [ "$DRY" = 1 ]; then
  show "$HERE/record.sh" "$OUT" "$PROJECT" "&"
else
  "$HERE/record.sh" "$OUT" "$PROJECT" & RECORDER=$!
fi
ENDPOINT=()
if [ "$GATEWAY" = 1 ]; then ENDPOINT=(--endpoint http://gateway:4318/v1/traces); fi
T0=$(date +%s)
START=$((T0 + WARMUP_S))
END=$((START + MEASURE_S))
SEND=("${COMPOSE[@]}" run --rm --no-deps -T loadgen send --duration "$((WARMUP_S + MEASURE_S))s" --out stdout
  ${FLEET_FLAGS[@]+"${FLEET_FLAGS[@]}"} ${ENDPOINT[@]+"${ENDPOINT[@]}"})
if [ "$DRY" = 1 ]; then
  show "${SEND[@]}" ">" "$OUT/fleet.jsonl"
else
  printf 'project %s\nstart %s\nend %s\n' "$PROJECT" "$START" "$END" > "$OUT/window.txt"
  # In the background, so a stop reaches the trap at once rather than when the generator ends
  "${SEND[@]}" > "$OUT/fleet.jsonl" & SENDER=$!
  wait "$SENDER"
  SENDER=""
  now=$(date +%s)
  if [ "$now" -lt "$END" ]; then # the generator stopped early: the window ends with it
    printf 'project %s\nstart %s\nend %s\n' "$PROJECT" "$START" "$now" > "$OUT/window.txt"
  fi
  kill -TERM "$RECORDER" 2>/dev/null || true
  wait "$RECORDER" 2>/dev/null || true
  RECORDER=""
fi

# --- summarize, in the generator's image ----------------------------------------------------------------------
# Mounted under its own name, which the summary's heading takes
STEP=$(basename "$OUT")
run docker run --rm --pull=never --network none --user "$(id -u):$(id -g)" \
  -v "$(cd "$OUT" 2>/dev/null && pwd || echo "$OUT"):/rec/$STEP" "$LOADTEST_FLEET_IMAGE" summarize "/rec/$STEP"

# --- setup.json: what a published result must state -----------------------------------------------------------
json_escape() { printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g'; }
json_list() { # each argument as a JSON string
  local first=1 a
  printf '['
  for a in "$@"; do
    if [ "$first" = 0 ]; then printf ','; fi
    first=0
    printf '"%s"' "$(json_escape "$a")"
  done
  printf ']'
}
write_setup() {
  local cpu ncpu mem os commit limits images c
  if [ "$(uname -s)" = Darwin ]; then
    cpu=$(sysctl -n machdep.cpu.brand_string); ncpu=$(sysctl -n hw.ncpu); mem=$(sysctl -n hw.memsize)
  else
    cpu=$(awk -F': ' '/^model name/ {print $2; exit}' /proc/cpuinfo 2>/dev/null || true); ncpu=$(nproc)
    mem=$(awk '/^MemTotal:/ {print $2 * 1024; exit}' /proc/meminfo)
  fi
  os="$(uname -srm)"
  commit=$(git rev-parse HEAD 2>/dev/null || echo unknown)
  limits=()
  images=()
  # The recorder's, which saw the generator while it ran; then any container it missed
  if [ -f "$OUT/limits.txt" ]; then
    while IFS= read -r c; do limits+=("$c"); done < "$OUT/limits.txt"
  fi
  for c in $(docker ps -a --filter "label=com.docker.compose.project=$PROJECT" --format '{{.Names}}'); do
    if ! grep -q "^$c " "$OUT/limits.txt" 2>/dev/null; then
      limits+=("$(docker inspect -f '{{.Name}} cpus={{.HostConfig.NanoCpus}}e-9 memory={{.HostConfig.Memory}}' "$c" | sed 's#^/##')")
    fi
    images+=("$(docker inspect -f '{{.Name}} {{.Config.Image}} {{.Image}}' "$c")")
  done
  for i in "$LOADTEST_BACKEND_IMAGE" "$LOADTEST_FLEET_IMAGE"; do
    images+=("$i $(docker image inspect -f '{{.Id}}' "$i" 2>/dev/null || echo missing)")
  done
  {
    printf '{\n  "commit": "%s",\n' "$commit"
    printf '  "host": {"os": "%s", "cpu": "%s", "cpus": %s, "memory_bytes": %s},\n' "$(json_escape "$os")" \
      "$(json_escape "$cpu")" "${ncpu:-0}" "${mem:-0}"
    printf '  "docker": {"cpus": %s, "memory_bytes": %s, "server": "%s"},\n' \
      "$(docker info --format '{{.NCPU}}')" "$(docker info --format '{{.MemTotal}}')" "$(docker info --format '{{.ServerVersion}}')"
    printf '  "images": %s,\n' "$(json_list ${images[@]+"${images[@]}"})"
    printf '  "limits": %s,\n' "$(json_list ${limits[@]+"${limits[@]}"})"
    printf '  "run": {"project": "%s", "gateway": %s, "gateway_sampling": "%s", "warmup_s": %s, "measure_s": %s, "window_start": %s, "window_end": %s},\n' \
      "$(json_escape "$PROJECT")" "$([ "$GATEWAY" = 1 ] && echo true || echo false)" "$(json_escape "$SAMPLING")" \
      "$WARMUP_S" "$MEASURE_S" "$START" "$END"
    printf '  "fleet_flags": %s\n}\n' "$(json_list ${FLEET_FLAGS[@]+"${FLEET_FLAGS[@]}"} ${ENDPOINT[@]+"${ENDPOINT[@]}"})"
  } > "$OUT/setup.json"
}
if [ "$DRY" = 1 ]; then show write_setup ">" "$OUT/setup.json"; else write_setup; fi
