import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, fireEvent, render, screen } from '../../test/utils';
import userEvent from '@testing-library/user-event';

// Mock useAuth before importing Login
const mockLogin = vi.fn();
const authState = { signupEnabled: false, firstRun: false };
vi.mock('../../auth/useAuth', () => ({
  useAuth: () => ({
    login: mockLogin,
    isAuthenticated: false,
    authEnabled: true,
    signupEnabled: authState.signupEnabled,
    firstRun: authState.firstRun,
    user: null,
    token: null,
    logout: vi.fn(),
    signup: vi.fn(),
  }),
}));

import { Login } from '../Login';

describe('Login', () => {
  beforeEach(() => {
    mockLogin.mockReset();
    authState.signupEnabled = false;
    authState.firstRun = false;
  });

  it('says where the first password is until the install sees its first span', () => {
    authState.firstRun = true;
    render(<Login />);
    expect(screen.getByText('First sign-in?')).toBeInTheDocument();
    expect(screen.getByText('docker compose logs backend')).toBeInTheDocument();
  });

  it('leaves the hint out once the install has data', () => {
    render(<Login />);
    expect(screen.queryByText('First sign-in?')).not.toBeInTheDocument();
  });

  it('never tells visitors of a sign-up server about the admin password', () => {
    authState.firstRun = true;
    authState.signupEnabled = true;
    render(<Login />);
    expect(screen.queryByText('First sign-in?')).not.toBeInTheDocument();
  });

  it('renders the sign-in heading', () => {
    render(<Login />);
    expect(screen.getByText('Sign in to AgentTel')).toBeInTheDocument();
  });

  it('renders the platform description', () => {
    render(<Login />);
    expect(screen.getByText('AI-powered observability platform')).toBeInTheDocument();
  });

  it('asks for an email or a username', () => {
    render(<Login />);
    const input = screen.getByLabelText('Email or username');
    expect(input).toHaveAttribute('type', 'text');
    expect(input).toHaveAttribute('autocomplete', 'username');
    expect(screen.getByText('Email or username')).toBeInTheDocument();
    expect(screen.queryByLabelText('Username')).not.toBeInTheDocument();
  });

  it('renders password input field', () => {
    render(<Login />);
    const passwordInput = screen.getByLabelText('Password');
    expect(passwordInput).toBeInTheDocument();
    expect(passwordInput).toHaveAttribute('type', 'password');
  });

  it('renders submit button', () => {
    render(<Login />);
    const button = screen.getByRole('button', { name: 'Sign in' });
    expect(button).toBeInTheDocument();
    expect(button).toHaveAttribute('type', 'submit');
  });

  it('submit button is disabled when fields are empty', () => {
    render(<Login />);
    const button = screen.getByRole('button', { name: 'Sign in' });
    expect(button).toBeDisabled();
  });

  it('submit button is enabled when both fields have values', async () => {
    const user = userEvent.setup();
    render(<Login />);

    await user.type(screen.getByLabelText('Email or username'), 'admin');
    await user.type(screen.getByLabelText('Password'), 'password123');

    const button = screen.getByRole('button', { name: 'Sign in' });
    expect(button).not.toBeDisabled();
  });

  it('calls login with username and password on submit', async () => {
    mockLogin.mockResolvedValue(undefined);
    const user = userEvent.setup();
    render(<Login />);

    await user.type(screen.getByLabelText('Email or username'), 'admin');
    await user.type(screen.getByLabelText('Password'), 'secret');
    await user.click(screen.getByRole('button', { name: 'Sign in' }));

    expect(mockLogin).toHaveBeenCalledWith('admin', 'secret');
  });

  it('sends an email as it was typed: the server looks it up', async () => {
    mockLogin.mockResolvedValue(undefined);
    const user = userEvent.setup();
    render(<Login />);

    await user.type(screen.getByLabelText('Email or username'), 'Jane@Example.com');
    await user.type(screen.getByLabelText('Password'), 'secret');
    await user.click(screen.getByRole('button', { name: 'Sign in' }));

    expect(mockLogin).toHaveBeenCalledWith('Jane@Example.com', 'secret');
  });

  it('shows error message when login fails', async () => {
    mockLogin.mockRejectedValue(new Error('Invalid credentials'));
    const user = userEvent.setup();
    render(<Login />);

    await user.type(screen.getByLabelText('Email or username'), 'admin');
    await user.type(screen.getByLabelText('Password'), 'wrong');
    await user.click(screen.getByRole('button', { name: 'Sign in' }));

    expect(await screen.findByText('Invalid credentials')).toBeInTheDocument();
  });

  it('shows generic error message for non-Error throws', async () => {
    mockLogin.mockRejectedValue('something went wrong');
    const user = userEvent.setup();
    render(<Login />);

    await user.type(screen.getByLabelText('Email or username'), 'admin');
    await user.type(screen.getByLabelText('Password'), 'wrong');
    await user.click(screen.getByRole('button', { name: 'Sign in' }));

    expect(await screen.findByText('Login failed')).toBeInTheDocument();
  });

  it('renders the sign-up link when sign-up is on', () => {
    authState.signupEnabled = true;
    render(<Login />);
    const signUpLink = screen.getByRole('link', { name: 'Sign up' });
    expect(signUpLink).toHaveAttribute('href', '/signup');
  });

  it('points to the admin instead when sign-up is off', () => {
    render(<Login />);
    expect(screen.queryByRole('link', { name: 'Sign up' })).not.toBeInTheDocument();
    expect(screen.getByText(/Ask your AgentTel admin to add you/)).toBeInTheDocument();
  });

  it('shows no demo logins and ignores ?demo=', () => {
    window.history.pushState({}, '', '/login?demo=example-team');
    try {
      render(<Login />);
      expect(screen.queryByText(/Demo credentials/i)).not.toBeInTheDocument();
      expect(document.body.textContent).not.toMatch(/example-team/);
      expect(screen.getByLabelText('Email or username')).toHaveValue('');
      expect(screen.getByLabelText('Password')).toHaveValue('');
    } finally {
      window.history.pushState({}, '', '/');
    }
  });

  it('explains how to reset a forgotten password', async () => {
    const user = userEvent.setup();
    render(<Login />);
    await user.click(screen.getByRole('button', { name: 'Forgot password?' }));
    expect(screen.getByText(/agenttel reset-password/)).toBeInTheDocument();
  });

  describe('keyboard order', () => {
    // What has focus: an input by its id, a button by its name
    const focused = () => {
      const el = document.activeElement as HTMLElement;
      return el.tagName === 'INPUT' ? `#${el.id}` : el.getAttribute('aria-label') || el.textContent;
    };
    const tabs = async (user: ReturnType<typeof userEvent.setup>, n: number, shift = false) => {
      const stops: (string | null)[] = [];
      for (let i = 0; i < n; i++) {
        await user.tab({ shift });
        stops.push(focused());
      }
      return stops;
    };
    const fillIn = async (user: ReturnType<typeof userEvent.setup>) => {
      // Sign in takes focus only once both fields are filled
      await user.type(screen.getByLabelText('Email or username'), 'admin');
      await user.type(screen.getByLabelText('Password'), 'secret');
    };

    it('Tab goes username, password, Forgot password?, Sign in; the show button stays with its field', async () => {
      const user = userEvent.setup();
      render(<Login />);
      await fillIn(user);
      await user.click(screen.getByLabelText('Email or username'));

      expect(await tabs(user, 4)).toEqual(['#password', 'Show password', 'Forgot password?', 'Sign in']);
    });

    it('Shift+Tab goes back the same way', async () => {
      const user = userEvent.setup();
      render(<Login />);
      await fillIn(user);
      act(() => screen.getByRole('button', { name: 'Sign in' }).focus());

      expect(await tabs(user, 4, true)).toEqual(['Forgot password?', 'Show password', '#password', '#username']);
    });

    it('keeps the label on the password field, and the reset help right after the button that opens it', async () => {
      const user = userEvent.setup();
      render(<Login />);
      const password = screen.getByLabelText('Password');
      const label = screen.getByText('Password', { selector: 'label' }) as HTMLLabelElement;
      expect(label.control).toBe(password);

      const forgot = screen.getByRole('button', { name: 'Forgot password?' });
      expect(forgot).toHaveAttribute('aria-expanded', 'false');
      await user.click(forgot);
      expect(forgot).toHaveAttribute('aria-expanded', 'true');
      const help = document.getElementById(forgot.getAttribute('aria-controls') ?? '');
      expect(help).toHaveTextContent('Ask your AgentTel admin to reset it.');

      // Read in order, the help comes after its button with the password field not in between
      const follows = (a: Node, b: Node) => Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
      expect(follows(forgot, help!)).toBe(true);
      expect(follows(forgot, password) && follows(password, help!)).toBe(false);
    });
  });

  it('shows loading state during login', async () => {
    // Make login hang so we can observe the loading state
    mockLogin.mockImplementation(() => new Promise(() => {}));
    const user = userEvent.setup();
    render(<Login />);

    await user.type(screen.getByLabelText('Email or username'), 'admin');
    await user.type(screen.getByLabelText('Password'), 'secret');
    await user.click(screen.getByRole('button', { name: 'Sign in' }));

    expect(screen.getByRole('button', { name: 'Signing in...' })).toBeDisabled();
  });

  it('renders the AT logo', () => {
    render(<Login />);
    expect(screen.getByText('AT')).toBeInTheDocument();
  });

  it('has placeholder text on inputs', () => {
    render(<Login />);
    expect(screen.getByPlaceholderText('Enter your email or username')).toBeInTheDocument();
    expect(screen.getByPlaceholderText('Enter your password')).toBeInTheDocument();
  });

  it('hides SSO and Remember me: neither works yet', () => {
    render(<Login />);
    expect(screen.queryByText('Sign in with SSO')).not.toBeInTheDocument();
    expect(screen.queryByLabelText('Remember me')).not.toBeInTheDocument();
  });

  it('shows them on the dev server for review', () => {
    vi.stubEnv('VITE_SHOW_HIDDEN', 'true');
    render(<Login />);
    expect(screen.getByText('Sign in with SSO')).toBeInTheDocument();
    expect(screen.getByLabelText('Remember me')).toBeInTheDocument();
    vi.unstubAllEnvs();
  });

  describe('the shake after a failed sign-in', () => {
    const failToSignIn = async () => {
      mockLogin.mockRejectedValue(new Error('Invalid credentials'));
      fireEvent.change(screen.getByLabelText('Email or username'), { target: { value: 'admin' } });
      fireEvent.change(screen.getByLabelText('Password'), { target: { value: 'wrong' } });
      fireEvent.click(screen.getByRole('button', { name: 'Sign in' }));
      await act(async () => {});
      expect(screen.getByText('Invalid credentials')).toBeInTheDocument();
    };
    const form = () => screen.getByRole('button', { name: 'Sign in' }).closest('form');

    beforeEach(() => {
      vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    });
    afterEach(() => {
      vi.useRealTimers();
    });

    it('ends after half a second', async () => {
      render(<Login />);
      await failToSignIn();
      expect(form()).toHaveStyle({ animation: 'shake 0.5s ease-in-out' });

      await act(async () => {
        vi.advanceTimersByTime(500);
      });
      expect(form()).not.toHaveStyle({ animation: 'shake 0.5s ease-in-out' });
    });

    it('leaves no timer behind when the page goes away mid-shake', async () => {
      const { unmount } = render(<Login />);
      vi.advanceTimersByTime(0); // jsdom's own timer, from the autofocus
      await failToSignIn();

      unmount();
      // A timer left here fires after the test environment is torn down: "window is not
      // defined", and the run exits 1 with every test passing
      expect(vi.getTimerCount()).toBe(0);
    });
  });
});
