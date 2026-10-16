from collections import deque
        # Per-tenant action history with each tenant getting an independent
        # ``deque(maxlen=N)`` - O(1) append operation.
        self._recent_actions_by_tenant: dict[str, deque[AgentAction]] = {}
        # For lifetime stats, query the audit log in Postgres.
        self._max_actions_per_tenant: int = 50
        # Number of actions exposed via ``/api/agents``.
        self._max_recent_actions_in_response: int = 20
        # Circuit-breaker: agent transitions to ERROR after this many
        # consecutive cycle failures.  Not tenant-partitioned by design —
        # assumes failures here reflect shared infra, not per-tenant data.
        # For per-tenant failure visibility, use metrics on (agent, tenant).
        self._max_consecutive_failures: int = 5
        # Observation fingerprinting — skip LLM when data unchanged.
        # Per-tenant: a fresh tenant must not match a cache entry from
        # another tenant whose observations happen to hash identically.
        self._last_fingerprint_by_tenant: dict[str, str] = {}
        self._last_analysis_by_tenant: dict[str, dict[str, object]] = {}
    def recent_actions_for_tenant(
        self, tenant_id: str | None = None,
    ) -> list[AgentAction]:
        """Return the per-tenant action history.

        When ``tenant_id`` is None, defaults to the current ContextVar tenant
        (set by the auth dependency on API requests, or by the scheduler on
        agent loops).  Returns a copy so callers can't mutate internal state.
        """

        tid = tenant_id if tenant_id is not None else get_tenant_id()
        return list(self._recent_actions_by_tenant.get(tid, []))

    def _append_action(self, action: AgentAction) -> None:
        """Record an action under its tenant_id.

        The per-tenant cap is enforced by the deque's ``maxlen`` — once the
        bucket is full, appending evicts the oldest entry automatically.
        """
        bucket = self._recent_actions_by_tenant.get(action.tenant_id)
        if bucket is None:
            bucket = deque(maxlen=self._max_actions_per_tenant)
            self._recent_actions_by_tenant[action.tenant_id] = bucket
        bucket.append(action)

        actions = self.recent_actions_for_tenant()
        sample_size = len(actions)
        actions_today = sum(1 for a in actions if a.created_at >= today_start)
        successful = sum(1 for a in actions if a.status in ("executed", "approved"))
            "overall": round(successful / sample_size * 100, 1) if sample_size > 0 else None,
            "sample_size_sufficient": sample_size >= 10,
            recent_actions=actions[-self._max_recent_actions_in_response:],
            # Observation fingerprinting: skip LLM if data is unchanged.
            # Cache is per-tenant — see _last_fingerprint_by_tenant.
            tid = self._get_tenant_id()
            cached_fingerprint = self._last_fingerprint_by_tenant.get(tid)
            cached_analysis = self._last_analysis_by_tenant.get(tid)
            if fingerprint == cached_fingerprint and cached_analysis:
                    "Agent %s tenant %s: observations unchanged, reusing cached analysis",
                    self.id, tid,
                analysis = cached_analysis
                self._last_fingerprint_by_tenant[tid] = fingerprint
                self._last_analysis_by_tenant[tid] = analysis
                    self._append_action(result)
            if self._consecutive_failures >= self._max_consecutive_failures:
