import { render, waitFor } from '@testing-library/react';
import { MemoryRouter, Routes, Route } from 'react-router';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { TooltipProvider } from '@/components/ui/tooltip';
import { toast } from 'sonner';

vi.mock('sonner', () => ({
  toast: { error: vi.fn(), info: vi.fn(), success: vi.fn(), warning: vi.fn() },
}));

vi.mock('@/api/auth', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/auth')>();
  return {
    ...actual,
    getAuthConfig: () =>
      Promise.resolve({ registration_enabled: false, password_login_enabled: true }),
    getOAuthProviders: () => Promise.resolve([]),
  };
});

import { LoginPage } from '../LoginPage';

describe('LoginPage after a failed SSO redirect', () => {
  it('drops the consumed error from the entry but keeps the router index', async () => {
    window.history.replaceState(
      { idx: 2, key: 'k', usr: { oauthError: 'access_denied' } },
      '',
      '/login',
    );
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });

    render(
      <QueryClientProvider client={queryClient}>
        <TooltipProvider>
          <MemoryRouter
            initialEntries={[{ pathname: '/login', state: { oauthError: 'access_denied' } }]}
          >
            <Routes>
              <Route path="/login" element={<LoginPage />} />
            </Routes>
          </MemoryRouter>
        </TooltipProvider>
      </QueryClientProvider>,
    );

    await waitFor(() => expect(toast.error).toHaveBeenCalled());
    expect(window.history.state).toEqual({ idx: 2, key: 'k', usr: null });
  });

  it('shows a generic message for an unknown error without echoing it', async () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });

    render(
      <QueryClientProvider client={queryClient}>
        <TooltipProvider>
          <MemoryRouter
            initialEntries={[{ pathname: '/login', state: { oauthError: 'Visit evil.example.com' } }]}
          >
            <Routes>
              <Route path="/login" element={<LoginPage />} />
            </Routes>
          </MemoryRouter>
        </TooltipProvider>
      </QueryClientProvider>,
    );

    await waitFor(() => expect(toast.error).toHaveBeenCalled());
    const message = vi.mocked(toast.error).mock.calls.at(-1)?.[0];
    expect(message).toBe('Sign-in failed. Please try again.');
  });

  it.each([
    'email_not_verified',
    'domain_not_allowed',
    'registration_disabled',
    'account_not_linkable',
    'account_inactive',
  ])('shows a specific message for the %s refusal', async (code) => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });

    render(
      <QueryClientProvider client={queryClient}>
        <TooltipProvider>
          <MemoryRouter initialEntries={[{ pathname: '/login', state: { oauthError: code } }]}>
            <Routes>
              <Route path="/login" element={<LoginPage />} />
            </Routes>
          </MemoryRouter>
        </TooltipProvider>
      </QueryClientProvider>,
    );

    await waitFor(() => expect(toast.error).toHaveBeenCalled());
    const message = vi.mocked(toast.error).mock.calls.at(-1)?.[0];
    expect(message).not.toBe('Sign-in failed. Please try again.');
    if (code === 'email_not_verified') {
      // A domain allowlist can require verification even without a matching account.
      expect(message).toContain('Verify your email with your identity provider');
      expect(message).not.toContain('already exists');
    }
  });
});
