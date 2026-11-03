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


def test_compose_mounts_that_config_where_clickhouse_merges_it():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    assert (
        f"./{CONFIG}:/etc/clickhouse-server/config.d/low-memory.xml:ro"
        in compose["services"]["clickhouse"]["volumes"]
    )
