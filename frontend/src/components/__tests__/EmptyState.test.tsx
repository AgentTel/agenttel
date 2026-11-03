import { describe, it, expect, vi } from 'vitest';
import { render, screen } from '../../test/utils';
import userEvent from '@testing-library/user-event';
import { EmptyState } from '../EmptyState';

describe('EmptyState', () => {
  it('renders title', () => {
    render(<EmptyState title="No agents found" />);
    expect(screen.getByText('No agents found')).toBeInTheDocument();
  });

  it('renders description when provided', () => {
    render(
      <EmptyState title="No agents" description="Start by creating an agent" />
    );
    expect(screen.getByText('Start by creating an agent')).toBeInTheDocument();
  });

  it('does not render description when not provided', () => {
    render(<EmptyState title="No agents" />);
    // Only the title paragraph should be present
    const paragraphs = document.querySelectorAll('p');
    expect(paragraphs).toHaveLength(1);
    expect(paragraphs[0]?.textContent).toBe('No agents');
  });

  it('renders action button when action is provided', () => {
    const onClick = vi.fn();
    render(
      <EmptyState
        title="No items"
        action={{ label: 'Create one', onClick }}
      />
    );
    const button = screen.getByRole('button', { name: 'Create one' });
    expect(button).toBeInTheDocument();
  });

  it('calls action onClick when button is clicked', async () => {
    const user = userEvent.setup();
    const onClick = vi.fn();
    render(
      <EmptyState
        title="No items"
        action={{ label: 'Create one', onClick }}
      />
    );
    await user.click(screen.getByRole('button', { name: 'Create one' }));
    expect(onClick).toHaveBeenCalledTimes(1);
  });

  it('does not render action button when action is not provided', () => {
    render(<EmptyState title="No items" />);
    expect(screen.queryByRole('button')).not.toBeInTheDocument();
  });

  it('renders with default icon (agents)', () => {
    render(<EmptyState title="No agents" />);
    // The SVG icon should be present
    const svg = document.querySelector('svg');
    expect(svg).toBeInTheDocument();
  });

  it('renders with different icon types without error', () => {
    const icons: Array<'agents' | 'services' | 'slos' | 'approvals'> = [
      'agents', 'services', 'slos', 'approvals',
    ];
    for (const icon of icons) {
      const { unmount } = render(<EmptyState title="Empty" icon={icon} />);
      expect(document.querySelector('svg')).toBeInTheDocument();
      unmount();
    }
  });

  it("draws a page's own icon", () => {
    render(<EmptyState title="Empty" icon={<span data-testid="own-icon" />} />);
    expect(screen.getByTestId('own-icon')).toBeInTheDocument();
  });

  it('has proper card-like styling', () => {
    render(<EmptyState title="Empty" />);
    const container = screen.getByText('Empty').closest('div.rounded-lg');
    expect(container).toBeInTheDocument();
    expect(container?.className).toContain('rounded-lg');
    expect(container?.className).toContain('border');
    expect(container?.className).toContain('text-center');
  });
});
