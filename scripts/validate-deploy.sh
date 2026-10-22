#!/usr/bin/env bash
# Post-deploy validation for AgentTel Platform
# Usage: ./scripts/validate-deploy.sh [--wait] [--timeout SECONDS]
#
# Env vars:
#   API_URL       — Backend URL (default: http://localhost:8000)
#   INGEST_URL    — OTLP ingest service URL (default: http://localhost:4318)
#   FRONTEND_URL  — Frontend URL (default: http://localhost:5173)

set -euo pipefail

API_URL="${API_URL:-http://localhost:8000}"
INGEST_URL="${INGEST_URL:-http://localhost:4318}"
FRONTEND_URL="${FRONTEND_URL:-http://localhost:5173}"
TIMEOUT="${TIMEOUT:-60}"
WAIT_MODE=false
MAX_RETRIES=10
RETRY_DELAY=5

# Parse arguments
while [[ $# -gt 0 ]]; do
  case $1 in
    --wait) WAIT_MODE=true; shift ;;
    --timeout) TIMEOUT="$2"; shift 2 ;;
    --help)
      echo "Usage: $0 [--wait] [--timeout SECONDS]"
      echo ""
      echo "Post-deploy validation for AgentTel Platform."
      echo ""
      echo "Options:"
      echo "  --wait      Retry checks until they pass or timeout"
      echo "  --timeout   Max wait time in seconds (default: 60)"
      echo ""
      echo "Environment variables:"
      echo "  API_URL       Backend URL (default: http://localhost:8000)"
      echo "  INGEST_URL    OTLP ingest service URL (default: http://localhost:4318)"
      echo "  FRONTEND_URL  Frontend URL (default: http://localhost:5173)"
      exit 0
      ;;
    *) echo "Unknown option: $1"; exit 1 ;;
  esac
done

PASS=0
FAIL=0
CHECKS=()

check() {
  local name="$1"
  local result="$2"
  if [ "$result" -eq 0 ]; then
    PASS=$((PASS + 1))
    CHECKS+=("PASS: $name")
    echo "  [PASS] $name"
  else
    FAIL=$((FAIL + 1))
    CHECKS+=("FAIL: $name")
    echo "  [FAIL] $name"
  fi
}

run_checks() {
  echo ""
  echo "=== AgentTel Deploy Validation ==="
  echo "API:      $API_URL"
  echo "Frontend: $FRONTEND_URL"
  echo ""

  # 1. Health/ready endpoint
  echo "Checking health..."
  HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" "$API_URL/health/ready" 2>/dev/null || echo "000")
  check "GET /health/ready returns 200" "$([ "$HTTP_CODE" = "200" ]; echo $?)"

  # 2. Full health endpoint
  HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" "$API_URL/health" 2>/dev/null || echo "000")
  check "GET /health returns 200" "$([ "$HTTP_CODE" = "200" ]; echo $?)"

  # 3. Auth status (should return 401 when auth enabled, or 200 when disabled)
  HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" "$API_URL/api/agents" 2>/dev/null || echo "000")
  check "GET /api/agents responds (200 or 401)" "$([ "$HTTP_CODE" = "200" ] || [ "$HTTP_CODE" = "401" ]; echo $?)"

  # 4. API smoke test — services endpoint
  HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" "$API_URL/api/services" 2>/dev/null || echo "000")
  check "GET /api/services responds" "$([ "$HTTP_CODE" = "200" ] || [ "$HTTP_CODE" = "401" ]; echo $?)"

  # 5. The ingest service answers OTLP on its own port (401 without an ingest key,
  #    200 or 400 with one; OTLP/HTTP answers a bad body with 400, not 422)
  HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" -X POST "$INGEST_URL/v1/traces" -H "Content-Type: application/json" -d '{}' 2>/dev/null || echo "000")
  check "POST $INGEST_URL/v1/traces responds (200, 400, or 401)" "$([ "$HTTP_CODE" = "200" ] || [ "$HTTP_CODE" = "400" ] || [ "$HTTP_CODE" = "401" ]; echo $?)"

  # 6. Frontend reachable
  HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" "$FRONTEND_URL" 2>/dev/null || echo "000")
  check "Frontend reachable" "$([ "$HTTP_CODE" = "200" ]; echo $?)"

  # 7. Health/live (liveness probe)
  HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" "$API_URL/health/live" 2>/dev/null || echo "000")
  check "GET /health/live returns 200" "$([ "$HTTP_CODE" = "200" ]; echo $?)"

  echo ""
  echo "=== Results: $PASS passed, $FAIL failed ==="
  echo ""
}

if [ "$WAIT_MODE" = true ]; then
  echo "Waiting for services to be ready (timeout: ${TIMEOUT}s)..."
  START_TIME=$(date +%s)
  ATTEMPT=0
  while true; do
    ELAPSED=$(( $(date +%s) - START_TIME ))
    if [ "$ELAPSED" -ge "$TIMEOUT" ]; then
      echo "Timeout reached after ${ELAPSED}s"
      run_checks
      exit 1
    fi
    ATTEMPT=$((ATTEMPT + 1))
    HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" "$API_URL/health/ready" 2>/dev/null || echo "000")
    # The ingest service starts separately; wait for it too.
    INGEST_CODE=$(curl -s -o /dev/null -w "%{http_code}" "$INGEST_URL/health" 2>/dev/null || echo "000")
    if [ "$HTTP_CODE" = "200" ] && [ "$INGEST_CODE" = "200" ]; then
      echo "Services ready after ${ELAPSED}s (attempt $ATTEMPT)"
      break
    fi
    echo "  Attempt $ATTEMPT: not ready (API HTTP $HTTP_CODE, ingest HTTP $INGEST_CODE), retrying in ${RETRY_DELAY}s..."
    sleep "$RETRY_DELAY"
  done
fi

run_checks

if [ "$FAIL" -gt 0 ]; then
  exit 1
fi
