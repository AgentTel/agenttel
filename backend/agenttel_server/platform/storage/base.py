    # ------------------------------------------------------------------
    # Ingest Usage (durable per-tenant ingestion counters)
    # ------------------------------------------------------------------

    @abc.abstractmethod
    async def record_ingest_usage(
    ) -> None: ...

    @abc.abstractmethod
    async def get_ingest_usage_totals(
        self, tenant_id: str, *, start_day: str | None = None, end_day: str | None = None,
    ) -> dict: ...

    @abc.abstractmethod
    async def get_ingest_usage_monthly(
        self, tenant_id: str, month: str,
    ) -> dict: ...

    @abc.abstractmethod
    async def get_ingest_usage_daily(
        self, tenant_id: str, *, start_day: str | None = None, end_day: str | None = None,
    ) -> list[dict]: ...

