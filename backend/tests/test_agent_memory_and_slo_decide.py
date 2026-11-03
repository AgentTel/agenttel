import pytest



# These tests seed memory directly under the ``"default"`` tenant key.  Force
# the tenant ContextVar to ``"default"`` before each test so reads via
# ``mem.get(...)`` resolve to the same partition the seed wrote to.  Without
# this the suite is order-dependent: a prior async test that left the
# ContextVar pointing at another tenant would silently invalidate the seed.
@pytest.fixture(autouse=True)
def default_tenant_context():
    clear_tenant_id()
    set_tenant_id("default")
    yield
    clear_tenant_id()

        agent.memory._stores.setdefault("default", {}).setdefault(f"burn_history_{slo_id}", []).append({
