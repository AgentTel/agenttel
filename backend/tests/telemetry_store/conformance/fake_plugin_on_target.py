"""The fake plugin with its budget maths reading an SLO's target. On an availability SLO the figures are the same;
on a latency SLO the target is milliseconds, and there is no burn rate."""

from __future__ import annotations

from agenttel_server.models.slo import SloDefinition
from agenttel_server.models.telemetry_store import SliBucket
from agenttel_server.platform.slo.definition import sli_counts
from agenttel_server.platform.slo.windows import bad_ratio, burn_rate
from tests.telemetry_store.conformance.fake_plugin import RouteWatcher, Seen, _plugin

AGENT_API_VERSION = 1


class ReadsTheTarget(RouteWatcher):
    def figures(self, slo: SloDefinition, bucket: SliBucket) -> Seen:
        counts = sli_counts(slo, bucket)
        bad = bad_ratio(counts)
        return {"sli": None if bad is None else 1 - bad, "burn_rate": burn_rate(counts, slo.target)}


register = _plugin(ReadsTheTarget)
