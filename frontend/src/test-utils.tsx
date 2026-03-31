import { render, RenderOptions } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { ReactElement } from 'react'

// Create a fresh QueryClient for each test
function createTestQueryClient() {
  return new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0 },
      mutations: { retry: false },
    },
  })
}

// Custom render that wraps with providers
export function renderWithProviders(
  ui: ReactElement,
  {
    route = '/',
    queryClient = createTestQueryClient(),
    ...options
  }: RenderOptions & { route?: string; queryClient?: QueryClient } = {}
) {
  function Wrapper({ children }: { children: React.ReactNode }) {
    return (
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={[route]}>
          {children}
        </MemoryRouter>
      </QueryClientProvider>
    )
  }
  return { ...render(ui, { wrapper: Wrapper, ...options }), queryClient }
}

// Mock agent data factory
export function createMockAgent(overrides = {}) {
  return {
    agent_id: 'slo-agent',
    name: 'SLO Agent',
    description: 'Proposes data-driven SLOs',
    status: 'running',
    last_heartbeat: new Date().toISOString(),
    loop_interval_seconds: 30,
    policy: 'auto_approve',
    sensitivity: 'medium',
    recent_actions: [],
    accuracy: { overall: 0.95, by_type: {} },
    config: {},
    ...overrides,
  }
}

// Mock service data factory
export function createMockService(overrides = {}) {
  return {
    name: 'payment-service',
    tier: 'critical',
    status: 'healthy',
    health_score: 92,
    error_rate: 0.01,
    p99_latency_ms: 120,
    throughput_rpm: 400,
    operations: [],
    dependencies: [],
    ...overrides,
  }
}

// Mock incident data factory
export function createMockIncident(overrides = {}) {
  return {
    id: 'inc-001',
    title: 'Anomaly on payment-service',
    service: 'payment-service',
    severity: 'critical',
    status: 'active',
    detected_at: new Date().toISOString(),
    description: 'Error rate spike detected',
    anomalies: [],
    ...overrides,
  }
}

// Mock SLO data factory
export function createMockSlo(overrides = {}) {
  return {
    id: 'slo-001',
    service_name: 'payment-service',
    operation: 'POST /api/payments',
    slo_type: 'availability',
    target: 0.999,
    window_days: 30,
    current_sli: 0.998,
    budget_remaining: 0.72,
    burn_rate_1h: 1.2,
    status: 'healthy',
    ...overrides,
  }
}

export { createTestQueryClient }
