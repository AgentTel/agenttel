import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, act } from '../../test/utils';
import userEvent from '@testing-library/user-event';
import { ToastProvider, useToast } from '../Toast';

// Helper component that triggers toast via a button
function ToastTrigger({ type, message }: { type: 'success' | 'error' | 'info'; message: string }) {
  const { addToast } = useToast();
  return (
    <button onClick={() => addToast(type, message)}>Show Toast</button>
  );
}

describe('ToastProvider', () => {
  beforeEach(() => {
    // Mock crypto.randomUUID
    vi.stubGlobal('crypto', {
      ...crypto,
      randomUUID: () => 'test-uuid-' + Math.random().toString(36).substring(7),
    });
  });

  it('renders children', () => {
    render(
      <ToastProvider>
        <div>Child content</div>
      </ToastProvider>
    );
    expect(screen.getByText('Child content')).toBeInTheDocument();
  });

  it('shows a success toast when triggered', async () => {
    const user = userEvent.setup();
    render(
      <ToastProvider>
        <ToastTrigger type="success" message="Operation completed" />
      </ToastProvider>
    );

    await user.click(screen.getByRole('button', { name: 'Show Toast' }));
    expect(screen.getByText('Operation completed')).toBeInTheDocument();
  });

  it('shows an error toast when triggered', async () => {
    const user = userEvent.setup();
    render(
      <ToastProvider>
        <ToastTrigger type="error" message="Something failed" />
      </ToastProvider>
    );

    await user.click(screen.getByRole('button', { name: 'Show Toast' }));
    expect(screen.getByText('Something failed')).toBeInTheDocument();
  });

  it('shows an info toast when triggered', async () => {
    const user = userEvent.setup();
    render(
      <ToastProvider>
        <ToastTrigger type="info" message="FYI update" />
      </ToastProvider>
    );

    await user.click(screen.getByRole('button', { name: 'Show Toast' }));
    expect(screen.getByText('FYI update')).toBeInTheDocument();
  });

  it('renders toast with role="alert"', async () => {
    const user = userEvent.setup();
    render(
      <ToastProvider>
        <ToastTrigger type="success" message="Alert message" />
      </ToastProvider>
    );

    await user.click(screen.getByRole('button', { name: 'Show Toast' }));
    const alerts = screen.getAllByRole('alert');
    expect(alerts.length).toBeGreaterThanOrEqual(1);
  });

  it('can show multiple toasts', async () => {
    const user = userEvent.setup();

    function MultiToastTrigger() {
      const { addToast } = useToast();
      return (
        <>
          <button onClick={() => addToast('success', 'Toast 1')}>First</button>
          <button onClick={() => addToast('error', 'Toast 2')}>Second</button>
        </>
      );
    }

    render(
      <ToastProvider>
        <MultiToastTrigger />
      </ToastProvider>
    );

    await user.click(screen.getByRole('button', { name: 'First' }));
    await user.click(screen.getByRole('button', { name: 'Second' }));

    expect(screen.getByText('Toast 1')).toBeInTheDocument();
    expect(screen.getByText('Toast 2')).toBeInTheDocument();
  });

  it('auto-dismisses success toast after 3 seconds', async () => {
    vi.useFakeTimers();
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });

    render(
      <ToastProvider>
        <ToastTrigger type="success" message="Will disappear" />
      </ToastProvider>
    );

    await user.click(screen.getByRole('button', { name: 'Show Toast' }));
    expect(screen.getByText('Will disappear')).toBeInTheDocument();

    act(() => {
      vi.advanceTimersByTime(3100);
    });

    expect(screen.queryByText('Will disappear')).not.toBeInTheDocument();

    vi.useRealTimers();
  });

  it('auto-dismisses error toast after 6 seconds', async () => {
    vi.useFakeTimers();
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });

    render(
      <ToastProvider>
        <ToastTrigger type="error" message="Error will persist longer" />
      </ToastProvider>
    );

    await user.click(screen.getByRole('button', { name: 'Show Toast' }));
    expect(screen.getByText('Error will persist longer')).toBeInTheDocument();

    // Still visible after 3 seconds
    act(() => {
      vi.advanceTimersByTime(3100);
    });
    expect(screen.getByText('Error will persist longer')).toBeInTheDocument();

    // Gone after 6 seconds total
    act(() => {
      vi.advanceTimersByTime(3100);
    });
    expect(screen.queryByText('Error will persist longer')).not.toBeInTheDocument();

    vi.useRealTimers();
  });

  it('dismisses toast when clicked', async () => {
    const user = userEvent.setup();
    render(
      <ToastProvider>
        <ToastTrigger type="success" message="Click to dismiss" />
      </ToastProvider>
    );

    await user.click(screen.getByRole('button', { name: 'Show Toast' }));
    const toast = screen.getByText('Click to dismiss').closest('[role="alert"]');
    expect(toast).toBeInTheDocument();

    await user.click(toast!);
    expect(screen.queryByText('Click to dismiss')).not.toBeInTheDocument();
  });
});

describe('useToast', () => {
  it('throws when used outside ToastProvider', () => {
    // Suppress console.error for the expected error
    vi.spyOn(console, 'error').mockImplementation(() => {});

    function BadComponent() {
      useToast();
      return null;
    }

    expect(() => {
      render(<BadComponent />);
    }).toThrow('useToast must be used within ToastProvider');
  });
});
