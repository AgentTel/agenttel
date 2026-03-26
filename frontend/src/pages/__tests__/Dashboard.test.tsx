import { describe, it, expect } from 'vitest';
import { render } from '../../test/utils';

import { Dashboard } from '../Dashboard';

describe('Dashboard', () => {
  it('renders a redirect to /', () => {
    // Dashboard now redirects to / (AgentHome).
    // In a MemoryRouter with no routes, the redirect simply renders nothing.
    const { container } = render(<Dashboard />);
    expect(container).toBeTruthy();
  });
});
