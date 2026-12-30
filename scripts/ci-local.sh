#!/bin/bash
# Runs the backend CI jobs from .github/workflows/ci.yml on this machine, on Linux with Python 3.12,
# so a failure shows up here before it shows up on a PR. Run it before pushing.
#
#   scripts/ci-local.sh [git-ref] [core]     default: HEAD core
#
# It tests a clean export of the ref, not the working tree. It only ever touches containers and a
# network it creates, with throwaway storage, and publishes no ports, so it can't reach a running
# stack's data. It removes its containers with their anonymous volumes (docker rm -v), never a named
# volume. Tests run on an internal Docker network with no way out, sharing one network namespace so
# that the services are on localhost, as in CI: the tests refuse any other host. Only installing
# packages has network access, and those stay in the agenttel-ci-* volumes between runs.
#
# Each job installs into its own venv volume, which every run empties first. To run one job twice at
# once, give each run its own CI_LOCAL_TAG: it is added to the venv and container names
# (agenttel-ci-venv-core-$CI_LOCAL_TAG), so neither run empties the other's venv. Untagged runs keep the
# plain names.
set -euo pipefail

ref="${1:-HEAD}"
jobs="${2:-core}"
python_image="python:3.12-slim"
postgres_image="postgres:16.13-alpine"
redis_image="redis:7-alpine"
clickhouse_image="clickhouse/clickhouse-server:26.8.32.14"

tag="${CI_LOCAL_TAG:-}"
if [[ -n "$tag" && ! "$tag" =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]*$ ]]; then
  echo "CI_LOCAL_TAG must be letters, digits, '_', '.' or '-', starting with a letter or digit" >&2
  exit 2
fi
venv_core="agenttel-ci-venv-core${tag:+-$tag}"

repo="$(git rev-parse --show-toplevel)"
sha="$(git -C "$repo" rev-parse --short "$ref")"
run="agenttel-ci-${tag:+$tag-}$$"
export_dir="$(mktemp -d)"
out_dir="${CI_LOCAL_OUT:-$export_dir/out}"
mkdir -p "$out_dir"

containers=("$run-python")

cleanup() {
  for name in ${containers[@]+"${containers[@]}"}; do
    docker rm -fv "$name" >/dev/null 2>&1 || true
  done
  docker network rm "$run" >/dev/null 2>&1 || true
  find "$export_dir" -mindepth 1 -maxdepth 1 ! -name out -exec rm -rf {} +
}
trap cleanup EXIT
trap 'exit 143' TERM INT

git -C "$repo" archive "$ref" | tar -x -C "$export_dir"
docker network create --internal "$run" >/dev/null

start_services() { # postgres image
  containers+=("$run-postgres" "$run-redis" "$run-clickhouse")
  docker run -d --rm --name "$run-postgres" --network "$run" --pull=never \
    -e POSTGRES_USER=agenttel -e POSTGRES_PASSWORD=agenttel_test -e POSTGRES_DB=agenttel_test \
    "$1" >/dev/null
  docker run -d --rm --name "$run-redis" --network "container:$run-postgres" --pull=never "$redis_image" >/dev/null
  docker run -d --rm --name "$run-clickhouse" --network "container:$run-postgres" --pull=never \
    -e CLICKHOUSE_USER=agenttel_admin -e CLICKHOUSE_PASSWORD=agenttel_test -e CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1 \
    "$clickhouse_image" >/dev/null
  until docker exec "$run-postgres" pg_isready -q -h 127.0.0.1 -d agenttel_test -U agenttel && \
        docker exec "$run-redis" redis-cli ping >/dev/null && \
        docker exec "$run-clickhouse" clickhouse-client --user agenttel_admin --password agenttel_test --query 'SELECT 1' >/dev/null 2>&1; do
    : # each check takes long enough to pace this
  done
}

stop_services() {
  docker rm -fv "$run-postgres" "$run-redis" "$run-clickhouse" >/dev/null
  containers=("$run-python")
}

in_python() { # network, volume, command
  docker run --rm --name "$run-python" --pull=never --network "$1" \
    -v "$export_dir:/w" -v "$2:/venv" -v agenttel-ci-pip:/root/.cache/pip \
    -w /w/backend \
    -e PYTHONDONTWRITEBYTECODE=1 \
    -e LLM_PROVIDER=anthropic -e LLM_API_KEY= -e STORAGE_BACKEND=postgres \
    -e DATABASE_URL=postgresql://agenttel:agenttel_test@localhost:5432/agenttel_test \
    -e REDIS_URL=redis://localhost:6379 \
    -e CLICKHOUSE_TEST_URL=http://localhost:8123 -e CLICKHOUSE_TEST_ADMIN_PASSWORD=agenttel_test \
    "$python_image" bash -euc "$3"
}

failed=0

gate() { # name, volume, command
  if in_python "container:$run-postgres" "$2" "$3" >"$out_dir/$1.txt" 2>&1; then
    echo "pass  $1  $(tail -1 "$out_dir/$1.txt" | cut -c1-90)"
  else
    failed=1
    echo "FAIL  $1  $(tail -1 "$out_dir/$1.txt" | cut -c1-90)"
    grep -E '^(FAILED|ERROR) ' "$out_dir/$1.txt" | cut -c1-170 || true
  fi
}

# Each run installs into an empty venv, as CI does, so the venv holds what the locks pin and nothing
# an older install left. Downloads stay in the pip cache volume.
fresh_venv='find /venv -mindepth 1 -delete && python -m venv /venv'
pytest_cmd='/venv/bin/pytest -q --tb=short --timeout=30 -m "not eval and not golden" -p no:cacheprovider'

# CI's Secret scan, on the host: it reads the history, which the export doesn't have.
if ! command -v gitleaks >/dev/null; then
  echo "skip  secrets  gitleaks isn't installed; CI still runs it"
elif gitleaks git "$repo" --log-opts="--full-history $ref" --redact --no-banner --log-level error >"$out_dir/secrets.txt" 2>&1; then
  echo "pass  secrets"
else
  failed=1
  echo "FAIL  secrets  see $out_dir/secrets.txt"
fi

if [[ "$jobs" == "core" ]]; then
  echo "== Backend (core) on $python_image at $sha"
  in_python bridge "$venv_core" "$fresh_venv
    /venv/bin/pip install -q --require-hashes -r requirements.txt -r requirements-dev.txt" >"$out_dir/install-core.txt" 2>&1
  start_services "$postgres_image"
  gate core-no-plugins "$venv_core" "/venv/bin/python -c \"from importlib.metadata import entry_points as e; assert not e(group='agenttel.plugins')\""
  gate core-ruff "$venv_core" '/venv/bin/ruff check agenttel_server/ tests/'
  gate core-imports "$venv_core" '/venv/bin/lint-imports'
  gate core-tests "$venv_core" "$pytest_cmd tests/"
  stop_services
fi

echo "Logs: $out_dir"
exit "$failed"
