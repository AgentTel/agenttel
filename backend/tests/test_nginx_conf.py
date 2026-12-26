"""frontend/nginx.conf looks its upstreams up per request, so a restarted backend stays reachable."""

import re
from pathlib import Path

CONF = (Path(__file__).parents[2] / "frontend" / "nginx.conf").read_text()


def test_no_upstream_is_resolved_only_at_start():
    """nginx resolves a literal proxy_pass host once, and then 502s when that service changes address."""
    targets = re.findall(r"proxy_pass\s+([^;]+);", CONF)
    assert targets
    assert [t for t in targets if not t.startswith("$")] == []


def test_the_upstream_variables_are_set_with_a_resolver_in_reach():
    assert "resolver 127.0.0.11" in CONF.split("location")[0]
    assert "set $backend http://backend:8000;" in CONF


def test_the_access_log_writes_no_query_string():
    """A socket's ticket, or whatever a link carries, rides in the query string: it never reaches the access log."""
    formats = dict(re.findall(r"log_format\s+(\S+)\s+((?:'[^']*'\s*)+);", CONF))
    assert set(formats) == {"no_query"}
    line = "".join(re.findall(r"'([^']*)'", formats["no_query"]))
    assert '"$request_method $request_path $server_protocol"' in line  # the path as asked for, up to its "?"
    for leaks in ("$request ", '$request"', "$request_uri", "$args", "$query_string", "$http_referer"):
        assert leaks not in line, leaks
    assert re.search(r'map \$request_uri \$request_path \{\s*default "-";\s*"~\^\(\?<(\w+)>\[\^\?\]\*\)" \$\1;\s*\}', CONF)
    assert '"$referer_path"' in line  # the referer up to its "?"
    assert re.search(r'map \$http_referer \$referer_path \{[^}]*"~\^\(\?<\w+>\[\^\?\]\+\)"', CONF)
    assert re.findall(r"access_log\s+([^;]+);", CONF) == ["/var/log/nginx/access.log no_query"]


def test_every_location_that_proxies_the_api_to_the_backend_sends_the_client_address():
    """The sign-up limit counts the client the bundled proxy saw: the last entry it appends."""
    locations = re.findall(r"location\s+(?:(?:=|~\*?|\^~)\s*)?(\S+)\s*\{([^{}]*)\}", CONF)
    assert len(locations) == len(re.findall(r"^\s*location\s", CONF, re.M))  # every location read, whatever its modifier
    to_backend = {path: body for path, body in locations if "/api/" in path and "proxy_pass $backend;" in body}
    assert set(to_backend) >= {"/api/", "/api/digest/send"}
    for path, body in to_backend.items():
        assert "proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;" in body, path


def test_the_ingest_locations_send_the_client_address_too():
    """Ingest's failed-key-lookup limit counts each client behind the bundled proxy, not the proxy itself."""
    locations = dict(re.findall(r"location\s+(?:(?:=|~\*?|\^~)\s*)?(\S+)\s*\{([^{}]*)\}", CONF))
    to_ingest = {path: body for path, body in locations.items() if "proxy_pass $ingest;" in body}
    assert set(to_ingest) == {"/v1/", "/api/ingest/spans"}
    for path, body in to_ingest.items():
        assert "proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;" in body, path
        assert "proxy_set_header X-Real-IP $remote_addr;" in body, path


def test_compose_gives_ingest_the_same_trusted_proxies_as_the_backend():
    compose = (Path(__file__).parents[2] / "docker-compose.yml").read_text()
    assert compose.count("- TRUSTED_PROXIES=${TRUSTED_PROXIES-frontend}") == 2


def test_every_location_that_proxies_sets_the_client_address_itself():
    """Left alone, nginx passes on the X-Forwarded-For a client wrote, and the backend believes nginx: each
    location that proxies writes it itself, so a client can't name its own address."""
    locations = re.findall(r"location\s+(?:(?:=|~\*?|\^~)\s*)?(\S+)\s*\{([^{}]*)\}", CONF)
    proxied = {path: body for path, body in locations if "proxy_pass" in body}
    assert set(proxied) >= {"/api/", "/ws/", "/health", "/v1/"}
    for path, body in proxied.items():
        assert "proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;" in body, path
        assert "proxy_set_header X-Real-IP $remote_addr;" in body, path
