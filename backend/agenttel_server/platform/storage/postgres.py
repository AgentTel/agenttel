    IngestUsageRepository,
-- Ingest usage — durable per-tenant ingestion counters (daily aggregates)
CREATE TABLE IF NOT EXISTS ingest_usage (
    tenant_id   TEXT NOT NULL,
    signal_type TEXT NOT NULL,
    day         TEXT NOT NULL,
    count       BIGINT NOT NULL DEFAULT 0,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (tenant_id, signal_type, day)
);
CREATE INDEX IF NOT EXISTS idx_ingest_usage_tenant_day ON ingest_usage(tenant_id, day);
CREATE INDEX IF NOT EXISTS idx_ingest_usage_day ON ingest_usage(day);

        self._ingest_usage = IngestUsageRepository()
    # ------------------------------------------------------------------
    # Ingest Usage
    # ------------------------------------------------------------------

    async def record_ingest_usage(
    ) -> None:

    async def get_ingest_usage_totals(
        self, tenant_id: str, *, start_day: str | None = None, end_day: str | None = None,
    ) -> dict:
        return await self._ingest_usage.get_tenant_totals(
            self.db, tenant_id, start_day=start_day, end_day=end_day,
        )

    async def get_ingest_usage_monthly(self, tenant_id: str, month: str) -> dict:
        return await self._ingest_usage.get_tenant_monthly(self.db, tenant_id, month)

    async def get_ingest_usage_daily(
        self, tenant_id: str, *, start_day: str | None = None, end_day: str | None = None,
    ) -> list[dict]:
        return await self._ingest_usage.get_tenant_daily(
            self.db, tenant_id, start_day=start_day, end_day=end_day,
        )

