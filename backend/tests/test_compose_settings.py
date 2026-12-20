"""A setting the docs and error messages tell an operator to set has to reach the container."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from agenttel_server.config import Settings

COMPOSE = Path(__file__).resolve().parents[2] / "docker-compose.yml"


@pytest.fixture
def compose() -> dict:
    return yaml.safe_load(COMPOSE.read_text())


@pytest.fixture
def backend(compose) -> dict:
    return compose["services"]["backend"]


@pytest.mark.parametrize("setting", [
    "MCP_ALLOWED_PRIVATE_DESTINATIONS",
    "MCP_SERVERS_CONFIG_PATH",
    "NOTIFY_ALLOWED_PRIVATE_DESTINATIONS",
    "PUBLIC_OTLP_ENDPOINT",
])
def test_the_backend_is_passed(backend, setting):
    assert f"{setting}=${{{setting}:-}}" in backend["environment"]


def test_the_tenant_rate_limit_defaults_as_the_settings_do(backend):
    default = Settings.model_fields["tenant_rate_limit_rpm"].default
    assert f"TENANT_RATE_LIMIT_RPM=${{TENANT_RATE_LIMIT_RPM:-{default}}}" in backend["environment"]


def test_the_sign_in_lifetime_defaults_as_the_settings_do(backend):
    default = Settings.model_fields["jwt_expire_minutes"].default
    assert f"JWT_EXPIRE_MINUTES=${{JWT_EXPIRE_MINUTES:-{default}}}" in backend["environment"]


def test_mcp_is_off_unless_the_install_turns_it_on(backend):
    assert "MCP_ENABLED=${MCP_ENABLED:-false}" in backend["environment"]
    assert Settings.model_fields["mcp_enabled"].default is False


def test_the_config_file_is_mounted_where_the_setting_says(backend):
    mounts = [v for v in backend["volumes"] if isinstance(v, str) and "MCP_SERVERS_CONFIG_PATH" in v]
    assert mounts == ["${MCP_SERVERS_CONFIG_PATH:-/dev/null}:${MCP_SERVERS_CONFIG_PATH:-/etc/agenttel/no_mcp_servers.json}:ro"]


# --- ports on this machine ---------------------------------------------------------------

@pytest.mark.parametrize("service,mapping", [
    ("frontend", "${UI_PORT:-3000}:3000"),
    ("ingest", "${OTLP_PORT:-4318}:4318"),
    ("backend", "${API_PORT:-8000}:8000"),
    ("postgres", "${POSTGRES_PORT:-5433}:5432"),
    ("redis", "${REDIS_PORT:-6380}:6379"),
])
def test_a_port_can_be_moved_and_stays_on_this_machine(compose, service, mapping):
    assert compose["services"][service]["ports"] == [f"127.0.0.1:{mapping}"]


def test_no_other_service_publishes_a_port(compose):
    publishing = {name for name, service in compose["services"].items() if service.get("ports")}
    assert publishing == {"frontend", "ingest", "backend", "postgres", "redis"}


def test_the_backend_shows_the_port_the_install_chose(backend):
    default = Settings.model_fields["otlp_port"].default
    assert f"OTLP_PORT=${{OTLP_PORT:-{default}}}" in backend["environment"]


# --- the network for other Compose projects ----------------------------------------------

def test_only_ingest_is_on_the_otlp_network_as_agenttel(compose):
    on_it = {name: s["networks"] for name, s in compose["services"].items() if "networks" in s}
    assert on_it == {"ingest": {"default": None, "otlp": {"aliases": ["agenttel"]}}}


def test_the_otlp_network_is_internal_so_ingest_finds_its_own_stores_first(compose):
    """On an ordinary network, a joined container called redis would answer for AgentTel's."""
    assert compose["networks"]["otlp"]["internal"] is True


def test_the_otlp_network_is_named_by_port_so_two_installs_never_share_it(compose, backend):
    name = compose["networks"]["otlp"]["name"]
    assert name == "agenttel-otlp${OTLP_PORT:+-$OTLP_PORT}"
    assert f"OTLP_NETWORK={name}" in backend["environment"]  # the name Connect your app shows
