/**
 * LoginPage conditional render based on
 * password_login_enabled from /auth/config.
 *
 * When password_login_enabled is false, the username/password form (LoginForm)
 * must NOT render; a "sign in with provider" message must appear.
 * When true or undefined (absent — back-compat), the form must render normally.
 */
import { render, screen, waitFor } from '@/test/test-utils';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Routes, Route } from 'react-router';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { TooltipProvider } from '@/components/ui/tooltip';
import { useAuthStore } from '@/stores/auth-store';

// Mock sonner to suppress toast effects during tests.
vi.mock('sonner', () => ({
  toast: { error: vi.fn(), info: vi.fn(), success: vi.fn(), warning: vi.fn() },
}));

// Mock use-auth so LoginForm does not require a live network.
vi.mock('@/hooks/use-auth', () => ({
  useAuth: () => ({
    login: vi.fn(),
    logout: vi.fn(),
    token: null,
    user: null,
    isAdmin: false,
    isEditor: false,
  }),
}));

// Partial mock: control getAuthConfig + getOAuthProviders; keep all other exports real.
const mockGetAuthConfig = vi.fn();
const mockGetOAuthProviders = vi.fn();
vi.mock('@/api/auth', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/auth')>();
  return {
    ...actual,
    getAuthConfig: () => mockGetAuthConfig(),
    getOAuthProviders: () => mockGetOAuthProviders(),
  };
});

// Import after mocks.
import { LoginPage } from '../LoginPage';

function makeWrapper() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  function Wrapper({ children: _children }: { children: React.ReactNode }) {
    return (
      <QueryClientProvider client={queryClient}>
        <TooltipProvider>
          <MemoryRouter initialEntries={['/login']}>
            <Routes>
              <Route path="/login" element={<LoginPage />} />
              <Route path="/" element={<div>HOME</div>} />
            </Routes>
          </MemoryRouter>
        </TooltipProvider>
      </QueryClientProvider>
    );
  }
  return { Wrapper, queryClient };
}

describe('LoginPage — password_login_enabled conditional render (SSO-03)', () => {
  beforeEach(() => {
    // Start as anonymous (no token).
    useAuthStore.setState({
      token: null,
      refreshToken: null,
      expiresAt: null,
      user: null,
    });
    vi.clearAllMocks();
    // Default: one OAuth provider configured so OAuthButtons renders.
    mockGetOAuthProviders.mockResolvedValue([
      { slug: 'github', display_name: 'GitHub', provider_type: 'github' },
    ]);
  });

  afterEach(() => {
    useAuthStore.setState({
      token: null,
      refreshToken: null,
      expiresAt: null,
      user: null,
    });
  });

  it('shows the username/password form when password_login_enabled is true', async () => {
    mockGetAuthConfig.mockResolvedValue({
      registration_enabled: false,
      password_login_enabled: true,
    });

    const { Wrapper } = makeWrapper();
    render(<LoginPage />, { wrapper: Wrapper });

    // Wait for config to resolve and form to appear.
    await waitFor(() => {
      expect(screen.getByLabelText(/username/i)).toBeInTheDocument();
    });
    expect(screen.getByLabelText('Password', { exact: true })).toBeInTheDocument();
    expect(screen.getByText(/use your geolens username and password/i)).toBeInTheDocument();
    expect(screen.queryByText(/sign in with your organization/i)).not.toBeInTheDocument();
    // Divider belongs above the OAuth buttons because a password form sits above it.
    expect(await screen.findByText(/or continue with/i)).toBeInTheDocument();
  });

  it('shows the username/password form when password_login_enabled is absent (back-compat)', async () => {
    mockGetAuthConfig.mockResolvedValue({
      registration_enabled: false,
      // password_login_enabled intentionally absent — older server.
    });

    const { Wrapper } = makeWrapper();
    render(<LoginPage />, { wrapper: Wrapper });

    await waitFor(() => {
      expect(screen.getByLabelText(/username/i)).toBeInTheDocument();
    });
    expect(screen.queryByText(/sign in with your organization/i)).not.toBeInTheDocument();
  });

  it('hides the username/password form and shows SSO-only message when password_login_enabled is false', async () => {
    mockGetAuthConfig.mockResolvedValue({
      registration_enabled: false,
      password_login_enabled: false,
    });

    const { Wrapper } = makeWrapper();
    render(<LoginPage />, { wrapper: Wrapper });

    // Wait for the SSO-only message to appear after config resolves.
    await waitFor(() => {
      expect(
        screen.getByText(/sign in with your organization/i)
      ).toBeInTheDocument();
    });
    // The username/password form must not render.
    expect(screen.queryByLabelText(/username/i)).not.toBeInTheDocument();
    // The password hint would describe fields this mode does not show.
    expect(screen.queryByText(/use your geolens username and password/i)).not.toBeInTheDocument();
    expect(screen.queryByLabelText('Password', { exact: true })).not.toBeInTheDocument();
    // SSO-only: OAuth buttons are the primary path, so the "or continue with"
    // divider must be suppressed (it has no password form to be an alternative to).
    expect(
      await screen.findByRole('button', { name: /sign in with github/i }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/or continue with/i)).not.toBeInTheDocument();
  });

  it('tells a visitor that signing in creates an account when registration is open', async () => {
    mockGetAuthConfig.mockResolvedValue({
      registration_enabled: true,
      password_login_enabled: false,
    });

    const { Wrapper } = makeWrapper();
    render(<LoginPage />, { wrapper: Wrapper });

    expect(await screen.findByText(/signing in for the first time creates your account/i)).toBeInTheDocument();
    expect(screen.queryByText(/sign in with your organization/i)).not.toBeInTheDocument();
  });

  it('keeps the administrator password button after the provider buttons', async () => {
    mockGetAuthConfig.mockResolvedValue({
      registration_enabled: false,
      password_login_enabled: false,
    });

    const { Wrapper } = makeWrapper();
    render(<LoginPage />, { wrapper: Wrapper });

    const provider = await screen.findByRole('button', { name: /sign in with github/i });
    const admin = screen.getByRole('button', { name: /sign in with an administrator password/i });
    expect(
      provider.compareDocumentPosition(admin) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it('reveals the password form via the admin break-glass link in SSO-only mode', async () => {
    // A manage_settings admin retains a server-side password break-glass
    // even when password_login_enabled is false; the UI must keep it reachable.
    const user = userEvent.setup();
    mockGetAuthConfig.mockResolvedValue({
      registration_enabled: false,
      password_login_enabled: false,
    });

    const { Wrapper } = makeWrapper();
    render(<LoginPage />, { wrapper: Wrapper });

    // Default SSO-only state: form hidden, break-glass disclosure present.
    await waitFor(() => {
      expect(screen.getByText(/sign in with your organization/i)).toBeInTheDocument();
    });
    expect(screen.queryByLabelText(/username/i)).not.toBeInTheDocument();
    const breakGlass = screen.getByRole('button', {
      name: /sign in with an administrator password/i,
    });

    // Clicking reveals the password form (the server still enforces the gate).
    await user.click(breakGlass);
    await waitFor(() => {
      expect(screen.getByLabelText(/username/i)).toBeInTheDocument();
    });
    expect(screen.getByLabelText('Password', { exact: true })).toBeInTheDocument();
  });

  it('shows the username/password form (fail-open) when /auth/config fetch rejects', async () => {
    // When the config endpoint errors, the login
    // page must fail OPEN — default to showing the password form rather than
    // permanently hiding it. A network error must not lock users out.
    mockGetAuthConfig.mockRejectedValue(new Error('Network error'));

    const { Wrapper } = makeWrapper();
    render(<LoginPage />, { wrapper: Wrapper });

    // After the error, the form must still render (fail-open / undefined → true).
    await waitFor(() => {
      expect(screen.getByLabelText(/username/i)).toBeInTheDocument();
    });
    expect(screen.getByLabelText('Password', { exact: true })).toBeInTheDocument();
    // The SSO-only message must NOT appear on error.
    expect(screen.queryByText(/sign in with your organization/i)).not.toBeInTheDocument();
  });
});
