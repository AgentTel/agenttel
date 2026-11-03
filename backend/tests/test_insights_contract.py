

# These tests seed memory directly under the ``"default"`` tenant key.  Force
# the tenant ContextVar to ``"default"`` before each test so reads via
# ``mem.get(...)`` resolve to the same partition the seed wrote to.
@pytest.fixture(autouse=True)
def default_tenant_context():
    clear_tenant_id()
    set_tenant_id("default")
    yield
    clear_tenant_id()

    agent.memory._stores.setdefault("default", {})["active_alerts"] = [
    agent.memory._stores.setdefault("default", {})["recommendations"] = ["Scale up API servers"]
    agent.memory._stores.setdefault("default", {})["incident_correlations"] = []
    agent.memory._stores.setdefault("default", {})["freeze_history_api"] = [
    agent.memory._stores.setdefault("default", {})["actions"] = [
