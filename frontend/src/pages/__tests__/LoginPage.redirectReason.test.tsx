import { render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { LoginPage } from '../LoginPage';

vi.mock('@/api/auth', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/auth')>()),
  getAuthConfig: vi.fn(() => new Promise(() => {})),
}));

function renderLogin(state: { from: string } | null) {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={[{ pathname: '/login', state }]}>
        <LoginPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe('LoginPage redirect reason', () => {
  it('says why a redirected visitor is here', () => {
    renderLogin({ from: '/import' });

    expect(screen.getByText('Sign in to continue.')).toBeInTheDocument();
  });

  it('gives no reason to a visitor who pressed Sign in on the home page', () => {
    renderLogin({ from: '/' });

    expect(screen.queryByText('Sign in to continue.')).not.toBeInTheDocument();
  });

  it('keeps the destination for an SSO sign-in, which reloads the app', () => {
    renderLogin({ from: '/datasets/abc#data' });

    expect(sessionStorage.getItem('geolens-login-redirect')).toBe('/datasets/abc#data');
  });

  it('drops the destination an unfinished sign-in left behind', () => {
    sessionStorage.setItem('geolens-login-redirect', '/datasets/abc');
    renderLogin(null);

    expect(sessionStorage.getItem('geolens-login-redirect')).toBeNull();
  });

  it('gives no reason on a direct visit', () => {
    renderLogin(null);

    expect(screen.queryByText('Sign in to continue.')).not.toBeInTheDocument();
  });
});
