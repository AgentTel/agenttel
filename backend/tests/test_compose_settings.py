"""A setting the docs and error messages tell an operator to set has to reach the container."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from agenttel_server.config import Settings

COMPOSE = Path(__file__).resolve().parents[2] / "docker-compose.yml"
DOCKERFILE = Path(__file__).resolve().parents[1] / "Dockerfile"


@pytest.fixture
def backend() -> dict:
    return yaml.safe_load(COMPOSE.read_text())["services"]["backend"]


@pytest.mark.parametrize("setting", [
    "MCP_ALLOWED_PRIVATE_DESTINATIONS",
    "MCP_SERVERS_CONFIG_PATH",
    "NOTIFY_ALLOWED_PRIVATE_DESTINATIONS",
])
def test_the_backend_is_passed(backend, setting):
    assert f"{setting}=${{{setting}:-}}" in backend["environment"]


def test_the_tenant_rate_limit_defaults_as_the_settings_do(backend):
    default = Settings.model_fields["tenant_rate_limit_rpm"].default
    assert f"TENANT_RATE_LIMIT_RPM=${{TENANT_RATE_LIMIT_RPM:-{default}}}" in backend["environment"]


def test_the_sign_up_limit_trusts_the_bundled_proxy_unless_the_install_empties_it(backend):
    """"-" and not ":-": TRUSTED_PROXIES set to nothing in .env trusts no proxy, where ":-" would put frontend back."""
    assert "TRUSTED_PROXIES=${TRUSTED_PROXIES-frontend}" in backend["environment"]


def test_the_sign_in_lifetime_defaults_as_the_settings_do(backend):
    default = Settings.model_fields["jwt_expire_minutes"].default
    assert f"JWT_EXPIRE_MINUTES=${{JWT_EXPIRE_MINUTES:-{default}}}" in backend["environment"]


def test_mcp_is_off_unless_the_install_turns_it_on(backend):
    assert "MCP_ENABLED=${MCP_ENABLED:-false}" in backend["environment"]
    assert Settings.model_fields["mcp_enabled"].default is False


def test_the_config_file_is_mounted_where_the_setting_says(backend):
    mounts = [v for v in backend["volumes"] if isinstance(v, str) and "MCP_SERVERS_CONFIG_PATH" in v]
    assert mounts == ["${MCP_SERVERS_CONFIG_PATH:-/dev/null}:${MCP_SERVERS_CONFIG_PATH:-/etc/agenttel/no_mcp_servers.json}:ro"]


@pytest.mark.parametrize(("service", "port"), [("backend", 8000), ("ingest", 4318)])
def test_compose_marks_each_server_unhealthy_by_its_health_endpoint(service, port):
    """/health: 503 while PostgreSQL or a configured Redis doesn't answer. Compose shows it, and
    restarts a container only when it exits."""
    check = yaml.safe_load(COMPOSE.read_text())["services"][service]["healthcheck"]
    assert check["test"] == ["CMD", "curl", "-f", f"http://localhost:{port}/health"]
    assert (check["interval"], check["timeout"], check["retries"], check["start_period"]) == ("15s", "5s", 3, "15s")


def test_the_image_checks_only_that_the_process_serves():
    """/health/live, so a platform that restarts unhealthy containers doesn't restart one for an outage."""
    [check] = [line for line in DOCKERFILE.read_text().splitlines() if line.strip().startswith("CMD curl")]
    assert check.split() == ["CMD", "curl", "-f", "http://localhost:${PORT}/health/live", "||", "exit", "1"]
