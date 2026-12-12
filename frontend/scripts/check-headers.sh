#!/bin/sh
# Checks that the web image sends its security headers (security-headers.conf) on a page, on deep
# links and on a built asset, and that nginx doesn't name its version. CI runs it on the built image.
#
#   docker run -d --name web -p 127.0.0.1:3080:3000 agenttel-frontend
#   frontend/scripts/check-headers.sh http://127.0.0.1:3080
#
# The values are written out here, not read from the config, so a header dropped from the config
# fails the check. Prints each URL with what is missing or wrong; exits 1 if anything is.
set -u
base="${1:?usage: check-headers.sh <base URL>}"
base="${base%/}"

tries=0
until curl -sf -o /dev/null "$base/"; do
  tries=$((tries + 1))
  if [ "$tries" -ge 30 ]; then echo "No answer from $base/ in 30 s"; exit 1; fi
  sleep 1
done

asset=$(curl -sf "$base/" | grep -o '/assets/[^"]*\.js' | head -n 1)
if [ -z "$asset" ]; then echo "No /assets/ script in $base/"; exit 1; fi

CSP="default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'self'; base-uri 'self'; form-action 'self'; object-src 'none'"
failed=0
headers=""

# values <name>: every value of that header in $headers, one per line (names match in any case).
values() {
  printf '%s\n' "$headers" | awk -v name="$1" '
    index($0, ":") { n = tolower(substr($0, 1, index($0, ":") - 1)); v = substr($0, index($0, ":") + 1)
                     sub(/^[ \t]+/, "", v); if (n == tolower(name)) print v }'
}

# one <name> <value>: the header is sent exactly once, with exactly this value.
one() {
  got=$(values "$1")
  if [ "$got" != "$2" ]; then
    echo "  $1: want \"$2\", got \"$(printf '%s' "$got" | tr '\n' '|')\""
    failed=1
  fi
}

# has <name> <value>: one of the header's values is this one.
has() {
  if ! values "$1" | grep -qxF -- "$2"; then
    echo "  $1: want a \"$2\", got \"$(values "$1" | tr '\n' '|')\""
    failed=1
  fi
}

# check <path> <Cache-Control value>
check() {
  echo "$base$1"
  headers=$(curl -sS -o /dev/null -D - "$base$1" | tr -d '\r')
  status=$(printf '%s\n' "$headers" | head -n 1 | cut -d' ' -f2)
  if [ "$status" != "200" ]; then echo "  status: want 200, got \"$status\""; failed=1; fi
  one Content-Security-Policy "$CSP"
  one X-Frame-Options "SAMEORIGIN"
  one X-Content-Type-Options "nosniff"
  one X-XSS-Protection "1; mode=block"
  one Referrer-Policy "strict-origin-when-cross-origin"
  one Permissions-Policy "camera=(), microphone=(), geolocation=()"
  one Server "nginx"
  has Cache-Control "$2"
}

check / "no-cache, no-store, must-revalidate"
check /decisions "no-cache, no-store, must-revalidate"
check /slos/an-slo "no-cache, no-store, must-revalidate"
check "$asset" "public, immutable"

if [ "$failed" -ne 0 ]; then echo "Security headers: FAILED"; exit 1; fi
echo "Security headers: ok"
