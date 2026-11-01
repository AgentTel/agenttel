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
