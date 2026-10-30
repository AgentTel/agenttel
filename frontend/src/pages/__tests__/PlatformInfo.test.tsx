import { describe, it, expect } from 'vitest';
import { storageLabel } from '../settings/GeneralSection';

// As GET /api/health/detail reports its stores.
describe('Settings: Platform storage', () => {
  it('names the database, then the telemetry store when it is another one', () => {
    expect(storageLabel({ database: { status: 'connected', backend: 'postgres' },
      telemetry_store: { status: 'connected', backend: 'clickhouse' } })).toBe('PostgreSQL + ClickHouse');
    expect(storageLabel({ database: { status: 'connected', backend: 'postgres' },
      telemetry_store: { status: 'connected', backend: 'postgres' } })).toBe('PostgreSQL');
  });
});
