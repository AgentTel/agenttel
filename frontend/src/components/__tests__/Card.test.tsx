import { describe, it, expect } from 'vitest';
import { render, screen } from '../../test/utils';
import Card, { CardHeader, CardTitle } from '../Card';

describe('Card', () => {
  it('renders children', () => {
    render(<Card>Card content</Card>);
    expect(screen.getByText('Card content')).toBeInTheDocument();
  });

  it('applies custom className', () => {
    render(<Card className="my-custom-class">Content</Card>);
    const card = screen.getByText('Content').closest('div');
    expect(card).toHaveClass('my-custom-class');
  });

  it('applies default padding (md)', () => {
    render(<Card>Content</Card>);
    const card = screen.getByText('Content').closest('div');
    expect(card?.className).toContain('p-4');
  });

  it('applies small padding', () => {
    render(<Card padding="sm">Content</Card>);
    const card = screen.getByText('Content').closest('div');
    expect(card?.className).toContain('p-3');
  });

  it('applies large padding', () => {
    render(<Card padding="lg">Content</Card>);
    const card = screen.getByText('Content').closest('div');
    expect(card?.className).toContain('p-6');
  });

  it('applies hover styles when hover is true', () => {
    render(<Card hover>Content</Card>);
    const card = screen.getByText('Content').closest('div');
    expect(card?.className).toContain('hover:shadow-card-hover');
    expect(card?.className).toContain('cursor-pointer');
  });

  it('does not apply hover styles by default', () => {
    render(<Card>Content</Card>);
    const card = screen.getByText('Content').closest('div');
    expect(card?.className).not.toContain('cursor-pointer');
  });

  it('applies custom border color when provided', () => {
    render(<Card borderColor="red-500">Content</Card>);
    const card = screen.getByText('Content').closest('div');
    expect(card?.className).toContain('border-red-500');
  });

  it('uses default border color when none provided', () => {
    render(<Card>Content</Card>);
    const card = screen.getByText('Content').closest('div');
    expect(card?.className).toContain('border-surface-200');
  });

  it('renders complex children', () => {
    render(
      <Card>
        <span data-testid="child-1">First</span>
        <span data-testid="child-2">Second</span>
      </Card>
    );
    expect(screen.getByTestId('child-1')).toBeInTheDocument();
    expect(screen.getByTestId('child-2')).toBeInTheDocument();
  });
});

describe('CardHeader', () => {
  it('renders children', () => {
    render(<CardHeader>Header content</CardHeader>);
    expect(screen.getByText('Header content')).toBeInTheDocument();
  });

  it('applies custom className', () => {
    render(<CardHeader className="extra-class">Header</CardHeader>);
    const header = screen.getByText('Header').closest('div');
    expect(header).toHaveClass('extra-class');
  });

  it('has flex layout by default', () => {
    render(<CardHeader>Header</CardHeader>);
    const header = screen.getByText('Header').closest('div');
    expect(header?.className).toContain('flex');
    expect(header?.className).toContain('items-center');
    expect(header?.className).toContain('justify-between');
  });
});

describe('CardTitle', () => {
  it('renders children as h3', () => {
    render(<CardTitle>My Title</CardTitle>);
    const heading = screen.getByText('My Title');
    expect(heading.tagName).toBe('H3');
  });

  it('has correct styling', () => {
    render(<CardTitle>My Title</CardTitle>);
    const heading = screen.getByText('My Title');
    expect(heading.className).toContain('font-medium');
    expect(heading.className).toContain('text-[var(--color-text-primary)]');
  });
});
