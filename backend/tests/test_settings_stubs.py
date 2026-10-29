"""Settings endpoints with nothing behind them say so (UX pass, hidden for launch).

They used to answer 200 and echo the body back, so the UI said "saved" while
nothing was stored.
"""

from __future__ import annotations

from httpx import AsyncClient


async def test_business_value_says_it_is_not_stored(client: AsyncClient):
    get = await client.get("/api/settings/business-value")
    post = await client.post("/api/settings/business-value", json={"services": {"checkout": {"cost_per_minute_downtime": 100}}})
    for resp in (get, post):
        assert resp.status_code == 501
        assert "aren't stored" in resp.json()["detail"]


async def test_preferences_say_they_are_not_stored(client: AsyncClient):
    get = await client.get("/api/settings/preferences")
    patch = await client.patch("/api/settings/preferences", json={"density": "compact"})
    for resp in (get, patch):
        assert resp.status_code == 501
        assert "aren't stored" in resp.json()["detail"]


async def test_llm_budget_says_it_is_not_stored(client: AsyncClient):
    """It echoed the body back, so LLM Usage said the budget was saved (#247)."""
    for path in ("/api/llm/usage/budget", "/api/llm-usage/budget"):  # the UI calls the second
        get = await client.get(path)
        post = await client.post(path, json={"monthly_budget_usd": 50, "alert_threshold_pct": 80})
        for resp in (get, post):
            assert resp.status_code == 501
            assert "aren't stored" in resp.json()["detail"]
