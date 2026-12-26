"""Tests for OpenAPI schema completeness and API documentation."""

from __future__ import annotations

from pathlib import Path
from typing import get_args

import pytest
from httpx import AsyncClient

from agenttel_server.models.drill import Anchored


@pytest.mark.asyncio
async def test_openapi_json_returns_200(client: AsyncClient):
    """The /openapi.json endpoint should return a valid JSON response."""
    resp = await client.get("/openapi.json")
    assert resp.status_code == 200
    schema = resp.json()
    assert "openapi" in schema
    assert "info" in schema
    assert "paths" in schema


@pytest.mark.asyncio
async def test_api_version_is_the_package_version(client: AsyncClient):
    """The API version in the OpenAPI spec is the package's, in pyproject.toml."""
    schema = (await client.get("/openapi.json")).json()
    pyproject = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text()
    assert f'version = "{schema["info"]["version"]}"' in pyproject


@pytest.mark.asyncio
async def test_api_title(client: AsyncClient):
    """The API title is the product's name, as the app and its tabs show it."""
    schema = (await client.get("/openapi.json")).json()
    assert schema["info"]["title"] == "AgentTel API"


@pytest.mark.asyncio
async def test_api_description_present(client: AsyncClient):
    """The API should have a meaningful description."""
    schema = (await client.get("/openapi.json")).json()
    desc = schema["info"]["description"]
    assert len(desc) > 50
    assert "observability" in desc.lower()


@pytest.mark.asyncio
async def test_contact_info(client: AsyncClient):
    """The OpenAPI spec should include contact information."""
    schema = (await client.get("/openapi.json")).json()
    contact = schema["info"]["contact"]
    assert contact["name"] == "AgentTel"
    assert "github.com" in contact["url"]


@pytest.mark.asyncio
async def test_license_info(client: AsyncClient):
    """The OpenAPI spec should include license information."""
    schema = (await client.get("/openapi.json")).json()
    license_info = schema["info"]["license"]
    assert license_info["name"] == "Apache 2.0"
    assert "apache.org" in license_info["url"]


@pytest.mark.asyncio
async def test_all_tag_descriptions_present(client: AsyncClient):
    """Every tag in the OpenAPI spec should have a description."""
    schema = (await client.get("/openapi.json")).json()
    tags = schema.get("tags", [])
    assert len(tags) > 0, "No tags found in OpenAPI spec"
    for tag in tags:
        assert "description" in tag, f"Tag '{tag['name']}' is missing a description"
        assert len(tag["description"]) > 5, (
            f"Tag '{tag['name']}' has a trivially short description"
        )


@pytest.mark.asyncio
async def test_expected_tags_exist(client: AsyncClient):
    """Key domain tags should be present in the spec."""
    schema = (await client.get("/openapi.json")).json()
    tag_names = {t["name"] for t in schema.get("tags", [])}
    expected_tags = {
        "auth", "services", "slos",
        "agents", "approvals", "audit", "notifications", "metrics",
        "tasks", "chat", "health",
    }
    missing = expected_tags - tag_names
    assert not missing, f"Missing tags: {missing}"


@pytest.mark.asyncio
async def test_services_endpoint_has_response_schema(client: AsyncClient):
    """The GET /api/services endpoint should define a structured response schema."""
    schema = (await client.get("/openapi.json")).json()
    services_path = schema["paths"].get("/api/services", {})
    get_op = services_path.get("get", {})
    # Should have a 200 response with a schema reference
    resp_200 = get_op.get("responses", {}).get("200", {})
    content = resp_200.get("content", {}).get("application/json", {})
    assert "schema" in content, "GET /api/services missing response schema"
    # The schema should reference our ServiceListResponse or have properties
    ref_or_props = content["schema"]
    assert "$ref" in ref_or_props or "properties" in ref_or_props




@pytest.mark.asyncio
async def test_slos_endpoint_has_response_schema(client: AsyncClient):
    """The GET /api/slos endpoint should define a structured response schema."""
    schema = (await client.get("/openapi.json")).json()
    path = schema["paths"].get("/api/slos", {})
    get_op = path.get("get", {})
    resp_200 = get_op.get("responses", {}).get("200", {})
    content = resp_200.get("content", {}).get("application/json", {})
    assert "schema" in content, "GET /api/slos missing response schema"


@pytest.mark.asyncio
async def test_agents_endpoint_has_response_schema(client: AsyncClient):
    """The GET /api/agents endpoint should define a structured response schema."""
    schema = (await client.get("/openapi.json")).json()
    path = schema["paths"].get("/api/agents", {})
    get_op = path.get("get", {})
    resp_200 = get_op.get("responses", {}).get("200", {})
    content = resp_200.get("content", {}).get("application/json", {})
    assert "schema" in content, "GET /api/agents missing response schema"


@pytest.mark.asyncio
async def test_approvals_endpoint_has_response_schema(client: AsyncClient):
    """The GET /api/approvals endpoint should define a structured response schema."""
    schema = (await client.get("/openapi.json")).json()
    path = schema["paths"].get("/api/approvals", {})
    get_op = path.get("get", {})
    resp_200 = get_op.get("responses", {}).get("200", {})
    content = resp_200.get("content", {}).get("application/json", {})
    assert "schema" in content, "GET /api/approvals missing response schema"


@pytest.mark.asyncio
async def test_audit_endpoint_has_response_schema(client: AsyncClient):
    """The GET /api/audit endpoint should define a structured response schema."""
    schema = (await client.get("/openapi.json")).json()
    path = schema["paths"].get("/api/audit", {})
    get_op = path.get("get", {})
    resp_200 = get_op.get("responses", {}).get("200", {})
    content = resp_200.get("content", {}).get("application/json", {})
    assert "schema" in content, "GET /api/audit missing response schema"


@pytest.mark.asyncio
async def test_key_endpoints_have_summaries(client: AsyncClient):
    """Key endpoints should have human-readable summaries in the OpenAPI spec."""
    schema = (await client.get("/openapi.json")).json()
    paths_to_check = [
        ("/api/services", "get"),
        ("/api/slos", "get"),
        ("/api/agents", "get"),
        ("/api/approvals", "get"),
        ("/api/audit", "get"),
    ]
    for path, method in paths_to_check:
        operation = schema["paths"].get(path, {}).get(method, {})
        assert "summary" in operation, f"{method.upper()} {path} missing summary"
        assert len(operation["summary"]) > 5, (
            f"{method.upper()} {path} has a trivially short summary"
        )


@pytest.mark.asyncio
async def test_key_endpoints_have_descriptions(client: AsyncClient):
    """Key endpoints should have detailed descriptions in the OpenAPI spec."""
    schema = (await client.get("/openapi.json")).json()
    paths_to_check = [
        ("/api/services", "get"),
        ("/api/slos", "get"),
        ("/api/agents", "get"),
    ]
    for path, method in paths_to_check:
        operation = schema["paths"].get(path, {}).get(method, {})
        assert "description" in operation, f"{method.upper()} {path} missing description"
        assert len(operation["description"]) > 20, (
            f"{method.upper()} {path} has a trivially short description"
        )


@pytest.mark.asyncio
async def test_the_breakdowns_say_when_by_time_is_anchored_each_way(client: AsyncClient):
    """By time's ``anchored`` is one of models.drill.Anchored: both breakdown routes name each of them."""
    schema = (await client.get("/openapi.json")).json()
    for path in ("/api/slos/{slo_id}/breakdown", "/api/services/{service_name}/breakdown"):
        description = schema["paths"][path]["get"]["description"]
        for value in get_args(Anchored):
            assert f"`{value}`" in description, (path, value)


@pytest.mark.asyncio
async def test_the_override_says_its_result_is_there_on_every_status_and_null_without_words(client: AsyncClient):
    """The override's answer has ``result`` on every approval_status, null where the action has no words yet: the
    schema has it required and nullable, and its description and the route's say so."""
    schema = (await client.get("/openapi.json")).json()
    answer = schema["components"]["schemas"]["FreezeOverrideResponse"]
    result = answer["properties"]["result"]
    assert "result" in answer["required"]
    assert {"type": "null"} in result["anyOf"]
    assert "present on every approval_status, and null where the action has no words yet" in result["description"]
    route = schema["paths"]["/api/error-budget/services/{service}/override"]["post"]["description"]
    assert "Every answer has result, the action's result in its words, null where the action has no words yet" in route


@pytest.mark.asyncio
async def test_the_audit_routes_say_a_wait_only_recorded_reads_as_a_wait(client: AsyncClient):
    """A wait isn't gated by policy: only recorded under record-only, its row reads "Waiting to propose a latency
    SLO" or "… an availability SLO", not "Would have …", and the summary counts it with the waits. Both routes
    say so."""
    schema = (await client.get("/openapi.json")).json()
    rows = schema["paths"]["/api/audit"]["get"]["description"]
    assert ("except a wait: a latency wait (skip_slo_proposal with input_data.hourly_readings) reads "
            "\"Waiting to propose a latency SLO\" and an availability wait (input_data.requests_so_far) "
            "\"Waiting to propose an availability SLO\", as one done does: a wait isn't gated by policy") in rows
    summary = schema["paths"]["/api/audit/summary"]["get"]["description"]
    assert "a wait isn't gated by policy, so one only recorded under record-only is in that group too" in summary
    assert "with `availability_wait` true" in summary


@pytest.mark.asyncio
async def test_schemas_section_has_response_models(client: AsyncClient):
    """The components/schemas section should contain our custom response models."""
    schema = (await client.get("/openapi.json")).json()
    schemas = schema.get("components", {}).get("schemas", {})
    # Check for at least some of our explicitly defined response models
    expected_schemas = [
        "ServiceListResponse",
        "IncidentListResponse",
        "SloListResponse",
        "AgentListEnvelope",
        "ApprovalListResponse",
        "AuditListResponse",
    ]
    found = [s for s in expected_schemas if s in schemas]
    assert len(found) >= 4, (
        f"Expected at least 4 custom schemas in components/schemas, "
        f"found: {found}. Available: {list(schemas.keys())[:20]}"
    )


@pytest.mark.asyncio
async def test_swagger_ui_returns_200(client: AsyncClient):
    """The Swagger UI page (/docs) should return 200."""
    resp = await client.get("/docs")
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_redoc_returns_200(client: AsyncClient):
    """The ReDoc page (/redoc) should return 200."""
    resp = await client.get("/redoc")
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_openapi_schema_has_paths(client: AsyncClient):
    """The OpenAPI spec should contain a reasonable number of API paths."""
    schema = (await client.get("/openapi.json")).json()
    paths = schema.get("paths", {})
    # We know there are at least: services, incidents, slos, agents, approvals,
    # audit, chat, notifications, metrics, tasks, health, demo, auth, ingest, etc.
    assert len(paths) >= 15, f"Expected at least 15 paths, found {len(paths)}"


@pytest.mark.asyncio
async def test_health_endpoint_tagged(client: AsyncClient):
    """The /health endpoint should be tagged with 'health'."""
    schema = (await client.get("/openapi.json")).json()
    health_op = schema["paths"].get("/health", {}).get("get", {})
    tags = health_op.get("tags", [])
    assert "health" in tags, f"/health endpoint tags: {tags}"


@pytest.mark.asyncio
async def test_service_detail_endpoint_has_schema(client: AsyncClient):
    """GET /api/services/{service_name} should have a response schema."""
    schema = (await client.get("/openapi.json")).json()
    path = schema["paths"].get("/api/services/{service_name}", {})
    get_op = path.get("get", {})
    resp_200 = get_op.get("responses", {}).get("200", {})
    content = resp_200.get("content", {}).get("application/json", {})
    assert "schema" in content, "GET /api/services/{service_name} missing response schema"
