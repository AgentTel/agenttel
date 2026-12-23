import { describe, it, expect } from 'vitest';
import { render, screen } from '../../test/utils';
import { PageHeader } from '../PageHeader';

describe('PageHeader', () => {
  it('renders title', () => {
    render(<PageHeader title="Dashboard" />);
    const heading = screen.getByRole('heading', { level: 1 });
    expect(heading).toHaveTextContent('Dashboard');
  });

  it('renders title as h1 element', () => {
    render(<PageHeader title="Agents" />);
    const heading = screen.getByRole('heading', { level: 1 });
    expect(heading.tagName).toBe('H1');
  });

  it('renders subtitle when provided', () => {
    render(<PageHeader title="Agents" subtitle="Manage your AI agents" />);
    expect(screen.getByText('Manage your AI agents')).toBeInTheDocument();
  });

  it('does not render subtitle when not provided', () => {
    render(<PageHeader title="Agents" />);
    // Only the h1 should be in the inner div
    const container = screen.getByRole('heading', { level: 1 }).parentElement;
    expect(container?.children).toHaveLength(1);
  });

  it('renders actions when provided', () => {
    render(
      <PageHeader
        title="Agents"
        actions={<button>Add Agent</button>}
      />
    );
    expect(screen.getByRole('button', { name: 'Add Agent' })).toBeInTheDocument();
  });

  it('does not render actions container when actions not provided', () => {
    render(<PageHeader title="Agents" />);
    // The outer flex container should only have the title div
    const heading = screen.getByRole('heading', { level: 1 });
    const outerContainer = heading.parentElement?.parentElement;
    expect(outerContainer?.children).toHaveLength(1);
  });

  it('renders multiple action elements', () => {
    render(
      <PageHeader
        title="SLOs"
        actions={
          <>
            <button>Create SLO</button>
            <button>Export</button>
          </>
        }
      />
    );
    expect(screen.getByRole('button', { name: 'Create SLO' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Export' })).toBeInTheDocument();
  });

  it('has correct title styling', () => {
    render(<PageHeader title="Test" />);
    const heading = screen.getByRole('heading', { level: 1 });
    expect(heading.className).toContain('text-2xl');
    expect(heading.className).toContain('font-semibold');
  });

  it('has correct subtitle styling', () => {
    render(<PageHeader title="Test" subtitle="A subtitle" />);
    const subtitle = screen.getByText('A subtitle');
    expect(subtitle.className).toContain('text-sm');
    expect(subtitle.className).toContain('text-[var(--color-text-secondary)]');
  });

  it('breaks a subtitle with no spaces, such as a trace ID, where the line ends', () => {
    render(<PageHeader title="Trace Detail" subtitle="Trace 60c7fe5b4d52cb4d876ec845c0cf1f92" />);
    expect(screen.getByText('Trace 60c7fe5b4d52cb4d876ec845c0cf1f92')).toHaveClass('[overflow-wrap:anywhere]');
  });

  it('renders all three props together', () => {
    render(
      <PageHeader
        title="Incidents"
        subtitle="Active and recent incidents"
        actions={<button>Create</button>}
      />
    );
    expect(screen.getByRole('heading', { level: 1, name: 'Incidents' })).toBeInTheDocument();
    expect(screen.getByText('Active and recent incidents')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Create' })).toBeInTheDocument();
  });
});
