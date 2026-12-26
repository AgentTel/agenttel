#!/usr/bin/env bash
# Runs the gallery screenshot tests (e2e/) in the official Playwright image, the one CI
# uses, so the baselines match CI's renders. Arguments go to `playwright test`:
#   npm run screens                     compare against the baselines
#   npm run screens:update              rewrite the baselines that changed, add new ones
#   npm run screens -- --project=phone  any other playwright test option
#
# The image runs on the Docker host's own architecture (arm64 on Apple silicon; CI is
# x86-64): checked side by side, its arm64 and x86-64 Chromium rendered the gallery
# byte-identically, and Chromium crashes under Docker Desktop's QEMU x86-64 emulation.
# SCREENS_PLATFORM=linux/amd64 forces x86-64 where emulation works (Rosetta).
#
# The container works on its own copy of the project in /app, with its Linux node_modules in
# a Docker volume per checkout and architecture, so nothing it installs can reach the host's
# node_modules (a volume nested in the bind-mounted folder once wrote Linux packages into a
# worktree's own). `npm ci` reruns only when package-lock.json changes. The screenshots and
# reports are copied back to this folder at the end.
set -euo pipefail
cd "$(dirname "$0")/.."

version=$(node -p "require('./package-lock.json').packages['node_modules/@playwright/test'].version")
platform=${SCREENS_PLATFORM:-linux/$(docker version --format '{{.Server.Arch}}')}
checkout=$(pwd -P | (shasum 2>/dev/null || sha1sum) | cut -c1-10)

exec docker run --rm --init --ipc=host --platform "$platform" \
  -v "$PWD":/src \
  -v "agenttel-screens-modules-$checkout-${platform##*/}":/app/node_modules \
  -v agenttel-screens-npm-cache:/root/.npm \
  -e CI -e HOST_UID="$(id -u)" -e HOST_GID="$(id -g)" \
  "mcr.microsoft.com/playwright:v$version-noble" \
  bash -c '
    # The project without anything the host built or installed
    tar -C /src --exclude=./node_modules --exclude=./dist \
      --exclude=./test-results --exclude=./playwright-report -cf - . | tar -C /app -xf - || exit
    cd /app
    lock=$(sha256sum package-lock.json | cut -d" " -f1)
    if [ "$(cat node_modules/.screens-lock 2>/dev/null)" != "$lock" ]; then
      npm ci --no-audit --no-fund --loglevel=error && echo "$lock" > node_modules/.screens-lock || exit
    fi
    npx playwright test "$@"; status=$?
    # Back to this folder: the baselines (as updated, stale ones removed) and the reports
    rm -rf /src/e2e/__screenshots__ /src/test-results /src/playwright-report
    cp -a e2e/__screenshots__ /src/e2e/
    for dir in test-results playwright-report; do [ -d "$dir" ] && cp -a "$dir" /src/; done
    # Files the container wrote belong to you, not root (Linux hosts)
    chown -R "$HOST_UID:$HOST_GID" /src/e2e/__screenshots__ /src/test-results /src/playwright-report 2>/dev/null
    exit $status
  ' screens "$@"
