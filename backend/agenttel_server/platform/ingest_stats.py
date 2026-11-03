"""Ingestion statistics tracking via Redis atomic counters.

Tracks both global (platform-wide) and per-tenant ingestion volumes.

"""
# Redis key prefixes
_TENANT_PREFIX = "agenttel:ingest:tenant"
_MONTHLY_PREFIX = "agenttel:ingest:monthly"


def _monthly_key(tenant_id: str) -> str:
    """Return the Redis hash key for the current calendar month."""
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    return f"{_MONTHLY_PREFIX}:{tenant_id}:{month}"


def _tenant_key(tenant_id: str) -> str:
    """Return the Redis hash key for a tenant's all-time counters."""
    return f"{_TENANT_PREFIX}:{tenant_id}"
        # Per-tenant in-memory fallback: {tenant_id: {field: count}}
        self._local_tenant: dict[str, dict[str, int]] = {}

    def _local_tenant_incr(self, tenant_id: str, field: str, amount: int) -> None:
        """Increment an in-memory per-tenant counter."""
        bucket = self._local_tenant.setdefault(tenant_id, {})
        bucket[field] = bucket.get(field, 0) + amount

        if count <= 0:
            return
            except Exception:

    async def record_spans(self, count: int = 1, errors: int = 0, tenant_id: str | None = None) -> None:
        """Record span ingestion (global + per-tenant)."""
        if tenant_id:
            self._local_tenant_incr(tenant_id, "spans_total", count)
            if errors > 0:
                self._local_tenant_incr(tenant_id, "spans_errors", errors)
                if errors > 0:

    async def record_metrics(self, count: int = 1, tenant_id: str | None = None) -> None:
        """Record metrics ingestion (global + per-tenant)."""
        if tenant_id:
            self._local_tenant_incr(tenant_id, "metrics_total", count)

    async def record_logs(self, count: int = 1, tenant_id: str | None = None) -> None:
        """Record logs ingestion (global + per-tenant)."""
        if tenant_id:
            self._local_tenant_incr(tenant_id, "logs_total", count)

        """Return current global ingestion statistics."""
    async def get_tenant_stats(self, tenant_id: str) -> dict:
        """Return ingestion statistics for a specific tenant.

        Returns both all-time totals and current-month usage.
        """
        if redis_client.available:
            try:
                all_time = await redis_client.hgetall(_tenant_key(tenant_id))
                monthly = await redis_client.hgetall(_monthly_key(tenant_id))
            except Exception:
                all_time = self._local_tenant.get(tenant_id, {})
                monthly = {}
        else:
            all_time = self._local_tenant.get(tenant_id, {})
            monthly = {}

        def _extract(src: dict, fallback: dict | None = None) -> dict:
            src = {k: int(v) for k, v in src.items()} if src else {}
            if not src and fallback:
                src = {k: int(v) for k, v in fallback.items()}
            spans = src.get("spans_total", 0)
            return {
                "spans": {
                    "total": spans,
                    "errors": src.get("spans_errors", 0),
                    "error_rate_pct": round(
                        src.get("spans_errors", 0) / spans * 100, 2
                    ) if spans > 0 else 0,
                },
                "metrics": {"total": src.get("metrics_total", 0)},
                "logs": {"total": src.get("logs_total", 0)},
            }

        month = datetime.now(timezone.utc).strftime("%Y-%m")
        local = self._local_tenant.get(tenant_id, {})

        return {
            "tenant_id": tenant_id,
            "all_time": _extract(all_time, local),
            "current_month": {
                "period": month,
                **_extract(monthly, local if not redis_client.available else None),
            },
        }

    async def get_tenant_monthly_stats(self, tenant_id: str, month: str) -> dict:
        """Return ingestion statistics for a tenant in a specific month.

        Args:
            tenant_id: The tenant identifier.
            month: Calendar month in ``YYYY-MM`` format.
        """
        key = f"{_MONTHLY_PREFIX}:{tenant_id}:{month}"
        if redis_client.available:
            try:
                raw = await redis_client.hgetall(key)
            except Exception:
                raw = {}
        else:
            raw = {}

        data = {k: int(v) for k, v in raw.items()} if raw else {}
        spans = data.get("spans_total", 0)

        return {
            "tenant_id": tenant_id,
            "period": month,
            "spans": {
                "total": spans,
                "errors": data.get("spans_errors", 0),
                "error_rate_pct": round(
                    data.get("spans_errors", 0) / spans * 100, 2
                ) if spans > 0 else 0,
            },
            "metrics": {"total": data.get("metrics_total", 0)},
            "logs": {"total": data.get("logs_total", 0)},
        }

        self._local_tenant.clear()
