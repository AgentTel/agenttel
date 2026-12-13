#!/bin/sh
# Checks that the web image sends its security headers (security-headers.conf) on every location in
# nginx.conf, on an error and on an answer nginx gives before it picks a location, and that nginx
# doesn't name its version. CI runs it on the built image:
#
#   docker network create web
#   docker run -d --name web --network web -p 127.0.0.1:3080:3000 agenttel-frontend
#   frontend/scripts/check-headers.sh http://127.0.0.1:3080
#
# Run the image on a network of its own: there nginx's resolver (Docker's DNS) answers at once, so
# with no backend each proxied location gives its 502 straight away.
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

# one <name> <values>: the header's values, in order and joined by "|", are exactly these. A header
# sent twice fails.
one() {
  got=$(values "$1" | tr '\n' '|')
  got="${got%|}"
  if [ "$got" != "$2" ]; then
    echo "  $1: want \"$2\", got \"$got\""
    failed=1
  fi
}

# check <path> <status, or "" for any> <Cache-Control values joined by "|", or "" to leave it
# unchecked> [curl options...]
check() {
  path="$1"; want="$2"; cache="$3"; shift 3
  echo "$base$path${want:+ ($want)}"
  headers=$(curl -sS --max-time 60 -o /dev/null -D - "$@" "$base$path" | tr -d '\r')
  status=$(printf '%s\n' "$headers" | head -n 1 | cut -d' ' -f2)
  if [ -n "$want" ] && [ "$status" != "$want" ]; then echo "  status: want $want, got \"$status\""; failed=1; fi
  one Content-Security-Policy "$CSP"
  one X-Frame-Options "SAMEORIGIN"
  one X-Content-Type-Options "nosniff"
  one X-XSS-Protection "0"
  one Referrer-Policy "strict-origin-when-cross-origin"
  one Permissions-Policy "camera=(), microphone=(), geolocation=()"
  one Server "nginx"
  if [ -n "$cache" ]; then one Cache-Control "$cache"; fi
}

# Pages and deep links (location /), and a built asset (location /assets/): each with its own
# location's Cache-Control and no other.
check / 200 "no-cache, no-store, must-revalidate"
check /decisions 200 "no-cache, no-store, must-revalidate"
check /slos/an-slo 200 "no-cache, no-store, must-revalidate"
check "$asset" 200 "max-age=31536000|public, immutable"
# An error: add_header leaves a header off one unless it says "always".
check /assets/no-such-file.js 404 ""
# Answered before nginx picks a location, so it carries only the server block's headers.
check / 400 "" -H "Content-Length: abc"
# A byte range past the end of a page: nginx would answer 416 and send each header twice, so
# nginx.conf turns byte ranges off (max_ranges 0).
check / "" "" -H "Range: bytes=99999999-"
# Each proxied location, whatever it answers: with no backend, nginx's own 502. A new location in
# nginx.conf gets a line here too.
check /api/health "" ""
check /api/digest/send "" ""
check /ws/events "" ""
check /v1/traces "" ""
check /api/ingest/spans "" ""
check /health "" ""

if [ "$failed" -ne 0 ]; then echo "Security headers: FAILED"; exit 1; fi
echo "Security headers: ok"
