import pytest



# These tests seed memory directly under the ``"default"`` tenant key.  Force
# the tenant ContextVar to ``"default"`` before each test so reads via
# ``mem.get(...)`` resolve to the same partition the seed wrote to.
@pytest.fixture(autouse=True)
def default_tenant_context():
    clear_tenant_id()
    set_tenant_id("default")
    yield
    clear_tenant_id()
        mem._stores.setdefault("default", {})["proposal_outcomes"] = [
        mem._stores.setdefault("default", {})["slo_breaches"] = [
        mem._stores.setdefault("default", {})["budget_events"] = [
        mem._stores.setdefault("default", {})["forecast_accuracy"] = [
