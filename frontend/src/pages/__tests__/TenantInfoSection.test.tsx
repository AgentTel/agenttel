import { describe, it, expect, vi } from 'vitest';
import { render } from '@testing-library/react';

// Settings → General's tenant card (hidden for now): what it says about the signed-in tenant.

vi.mock('../../hooks/useMe', () => ({
  useMe: () => ({
    data: { tenant_id: 't-1', tenant_name: 'Acme', tenant_slug: 'acme' },
    isPending: false,
  }),
}));

import { TenantInfoSection } from '../settings/TenantInfoSection';

describe('TenantInfoSection', () => {
  it('shows the tenant name, slug and id', () => {
    const { container } = render(<TenantInfoSection />);

    const terms = [...container.querySelectorAll('dt')].map((dt) => dt.textContent);
    const details = [...container.querySelectorAll('dd')].map((dd) => dd.textContent);
    expect(terms).toEqual(['Name', 'Slug', 'Tenant ID']);
    expect(details).toEqual(['Acme', 'acme', 't-1']);
  });
});
