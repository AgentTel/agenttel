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
