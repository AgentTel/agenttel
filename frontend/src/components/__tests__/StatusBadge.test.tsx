import { describe, it, expect } from 'vitest';
import { render, screen } from '../../test/utils';
import { StatusBadge } from '../StatusBadge';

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

  it('applies green styles for running variant', () => {
    render(<StatusBadge variant="running" />);
    const badge = screen.getByText('running');
    expect(badge.className).toContain('bg-green-50');
    expect(badge.className).toContain('text-green-700');
  });

  it('applies red styles for error variant', () => {
    render(<StatusBadge variant="error" />);
    const badge = screen.getByText('error');
    expect(badge.className).toContain('bg-red-50');
    expect(badge.className).toContain('text-red-700');
  });

  it('applies amber styles for pending variant', () => {
    render(<StatusBadge variant="pending" />);
    const badge = screen.getByText('pending');
    expect(badge.className).toContain('bg-amber-50');
    expect(badge.className).toContain('text-amber-700');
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
    expect(screen.getByText('critical').className).toContain('bg-red-50');

    rerender(<StatusBadge variant="high" />);
    expect(screen.getByText('high').className).toContain('bg-orange-50');

    rerender(<StatusBadge variant="medium" />);
    expect(screen.getByText('medium').className).toContain('bg-amber-50');

    rerender(<StatusBadge variant="low" />);
    expect(screen.getByText('low').className).toContain('bg-blue-50');
  });

  it('renders incident status variants correctly', () => {
    const { rerender } = render(<StatusBadge variant="active" />);
    expect(screen.getByText('active').className).toContain('bg-red-50');

    rerender(<StatusBadge variant="mitigated" />);
    expect(screen.getByText('mitigated').className).toContain('bg-amber-50');

    rerender(<StatusBadge variant="resolved" />);
    expect(screen.getByText('resolved').className).toContain('bg-green-50');
  });

  it('renders health variants correctly', () => {
    const { rerender } = render(<StatusBadge variant="healthy" />);
    expect(screen.getByText('healthy').className).toContain('bg-green-50');

    rerender(<StatusBadge variant="warning" />);
    expect(screen.getByText('warning').className).toContain('bg-amber-50');

    rerender(<StatusBadge variant="degraded" />);
    expect(screen.getByText('degraded').className).toContain('bg-red-50');
  });
});
