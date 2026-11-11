import { describe, it, expect } from 'vitest';
import { render, screen } from '../../test/utils';
import { StatusBadge } from '../StatusBadge';

// A palette shade (bg-red-50, text-green-700, …) stays light in dark mode: the badge uses tokens.
const RAW_PALETTE = /(?<![\w-])(?:text|bg|border)-(?:red|green|amber|yellow|blue|gray|slate|emerald|orange|indigo|violet|purple)-\d{2,3}(?![\w-])/;

const VARIANTS = [
  'running', 'idle', 'stopped', 'error',
  'critical', 'high', 'medium', 'low',
  'pending', 'approved', 'rejected',
  'active', 'mitigated', 'resolved',
  'healthy', 'warning', 'degraded', 'unknown',
  'info', 'success', 'background', 'standard', 'availability', 'latency',
];

describe('StatusBadge', () => {
  it('renders the variant as text when no label provided', () => {
    render(<StatusBadge variant="running" />);
    expect(screen.getByText('running')).toBeInTheDocument();
  });

  it('renders custom label when provided', () => {
    render(<StatusBadge variant="running" label="Active" />);
    expect(screen.getByText('Active')).toBeInTheDocument();
    expect(screen.queryByText('running')).not.toBeInTheDocument();
  });

  it('applies the ok tokens for running variant', () => {
    render(<StatusBadge variant="running" />);
    const badge = screen.getByText('running');
    expect(badge.className).toContain('bg-ok-soft');
    expect(badge.className).toContain('text-ok-text');
  });

  it('applies the bad tokens for error variant', () => {
    render(<StatusBadge variant="error" />);
    const badge = screen.getByText('error');
    expect(badge.className).toContain('bg-bad-soft');
    expect(badge.className).toContain('text-bad-text');
  });

  it('applies the warn tokens for pending variant', () => {
    render(<StatusBadge variant="pending" />);
    const badge = screen.getByText('pending');
    expect(badge.className).toContain('bg-warn-soft');
    expect(badge.className).toContain('text-warn-text');
  });

  it('applies gray styles for stopped variant', () => {
    render(<StatusBadge variant="stopped" />);
    const badge = screen.getByText('stopped');
    expect(badge.className).toContain('bg-surface-100');
    expect(badge.className).toContain('text-surface-600');
  });

  it('falls back to unknown styles for unrecognized variant', () => {
    render(<StatusBadge variant="nonexistent" />);
    const badge = screen.getByText('nonexistent');
    expect(badge.className).toContain('bg-surface-100');
    expect(badge.className).toContain('text-surface-600');
  });

  it('renders dot mode with dot element', () => {
    render(<StatusBadge variant="running" dot />);
    const text = screen.getByText('running');
    // In dot mode, the text is inside a wrapping span with a dot sibling
    const wrapper = text.closest('span.inline-flex');
    expect(wrapper).toBeInTheDocument();
    // Find the dot element (the small colored circle)
    const dotEl = wrapper?.querySelector('span.w-2.h-2.rounded-full');
    expect(dotEl).toBeInTheDocument();
    expect(dotEl?.className).toContain('bg-ok-text');
  });

  it('applies small size by default', () => {
    render(<StatusBadge variant="running" />);
    const badge = screen.getByText('running');
    expect(badge.className).toContain('text-xs');
  });

  it('applies medium size', () => {
    render(<StatusBadge variant="running" size="md" />);
    const badge = screen.getByText('running');
    expect(badge.className).toContain('text-sm');
  });

  it('renders severity variants correctly', () => {
    const { rerender } = render(<StatusBadge variant="critical" />);
    expect(screen.getByText('critical').className).toContain('bg-bad-soft');

    // Orange has no token: it mixes warn and bad
    rerender(<StatusBadge variant="high" />);
    expect(screen.getByText('high').className).toContain('var(--warn-soft)_50%,var(--bad-soft)');

    rerender(<StatusBadge variant="medium" />);
    expect(screen.getByText('medium').className).toContain('bg-warn-soft');

    rerender(<StatusBadge variant="low" />);
    expect(screen.getByText('low').className).toContain('bg-accent-soft');
  });

  it('renders incident status variants correctly', () => {
    const { rerender } = render(<StatusBadge variant="active" />);
    expect(screen.getByText('active').className).toContain('bg-bad-soft');

    rerender(<StatusBadge variant="mitigated" />);
    expect(screen.getByText('mitigated').className).toContain('bg-warn-soft');

    rerender(<StatusBadge variant="resolved" />);
    expect(screen.getByText('resolved').className).toContain('bg-ok-soft');
  });

  it('renders health variants correctly', () => {
    const { rerender } = render(<StatusBadge variant="healthy" />);
    expect(screen.getByText('healthy').className).toContain('bg-ok-soft');

    rerender(<StatusBadge variant="warning" />);
    expect(screen.getByText('warning').className).toContain('bg-warn-soft');

    rerender(<StatusBadge variant="degraded" />);
    expect(screen.getByText('degraded').className).toContain('bg-bad-soft');
  });

  it('draws latency in the fe violet, not mixed from a status colour', () => {
    render(<StatusBadge variant="latency" />);
    const badge = screen.getByText('latency');
    expect(badge.className).toContain('bg-fe-soft');
    expect(badge.className).toContain('text-fe-text');
    expect(badge.className).not.toMatch(/var\(--(bad|warn|ok)/);
  });

  it('keeps every variant and its word, in tokens that follow dark mode', () => {
    for (const variant of VARIANTS) {
      const { unmount } = render(<StatusBadge variant={variant} />);
      const badge = screen.getByText(variant);
      expect(badge).toHaveAttribute('aria-label', `Status: ${variant}`);
      expect(badge.className, variant).not.toMatch(RAW_PALETTE);
      expect(badge.className, variant).not.toContain('undefined');
      unmount();
    }
  });

  it('keeps the words of the SLO and service statuses', () => {
    const words = { at_risk: 'At risk', breached: 'Breached', stale: 'Out of date', warming_up: 'Warming up', no_data: 'No data', no_slo: 'No SLO' };
    for (const [variant, word] of Object.entries(words)) {
      const { unmount } = render(<StatusBadge variant={variant} />);
      expect(screen.getByText(word)).toHaveAttribute('aria-label', `Status: ${variant}`);
      unmount();
    }
  });

  it('keeps the trace pages\' words', () => {
    render(
      <>
        <StatusBadge variant="error" label="ERROR" />
        <StatusBadge variant="success" label="OK" />
        <StatusBadge variant="error" label="HAS ERRORS" size="md" />
      </>,
    );
    expect(screen.getByText('ERROR').className).toContain('text-bad-text');
    expect(screen.getByText('OK').className).toContain('text-ok-text');
    expect(screen.getByText('HAS ERRORS').className).toContain('text-sm');
  });
});
