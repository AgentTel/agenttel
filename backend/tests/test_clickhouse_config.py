"""The ClickHouse config the stack runs with: nothing leaves the machine on its own."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
CONFIG = "deploy/clickhouse/config.d/low-memory.xml"


def test_crash_reports_are_off():
    """The image's own config.xml turns them on, sending to crash.clickhouse.com."""
    reports = ET.parse(ROOT / CONFIG).getroot().find("send_crash_reports")
    assert reports is not None
    assert reports.findtext("enabled") == "false"
    assert reports.findtext("send_logical_errors") == "false"


def test_it_listens_on_ipv4_only():
    """The image listens on :: and 0.0.0.0 (config.d/docker_related_config.xml). The compose
    network has no IPv6, so :: failed with a warning on each port at every start. Fragments
    merge in file-name order, so this one comes after the image's and removes both."""
    assert Path(CONFIG).name > "docker_related_config.xml"
    hosts = ET.parse(ROOT / CONFIG).getroot().findall("listen_host")
    assert [(h.get("remove"), h.text) for h in hosts] == [("1", None), ("1", None), (None, "0.0.0.0")]


def test_compose_mounts_that_config_where_clickhouse_merges_it():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    assert (
        f"./{CONFIG}:/etc/clickhouse-server/config.d/low-memory.xml:ro"
        in compose["services"]["clickhouse"]["volumes"]
    )
