import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { TooltipProvider } from '@/components/ui/tooltip';
import { AppLayout } from '../AppLayout';
import { useEdition } from '@/hooks/use-edition';
import { useBranding } from '@/hooks/use-settings';
import { useAuthStore } from '@/stores/auth-store';

const permissionState = vi.hoisted(() => ({
  manageUsers: false,
  manageSettings: false,
  manageTenants: false,
}));

vi.mock('@/hooks/use-permissions', () => ({
  usePermissions: () => ({
    can: (capability: string) =>
      capability === 'manage_users'
        ? permissionState.manageUsers
        : capability === 'manage_settings'
          ? permissionState.manageSettings
          : capability === 'manage_tenants' && permissionState.manageTenants,
    permissions: {},
    isLoading: false,
  }),
}));

vi.mock('@/hooks/use-edition', () => ({
  useEdition: vi.fn(),
}));

vi.mock('@/hooks/use-settings', () => ({
  useBranding: vi.fn(),
  useFeatureFlags: vi.fn(() => ({ data: undefined, isLoading: false, isError: false })),
}));

const mockedUseEdition = vi.mocked(useEdition);
const mockedUseBranding = vi.mocked(useBranding);

function renderAppLayout(initialEntries: string[] = ['/']) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <TooltipProvider>
        <MemoryRouter initialEntries={initialEntries}>
          <AppLayout />
        </MemoryRouter>
      </TooltipProvider>
    </QueryClientProvider>,
  );
}

describe('AppLayout', () => {
  beforeEach(() => {
    permissionState.manageUsers = false;
    permissionState.manageSettings = false;
    permissionState.manageTenants = false;
    useAuthStore.setState({ token: null, refreshToken: null, expiresAt: null, user: null });
    mockedUseEdition.mockReturnValue({
      edition: 'community',
      features: [],
      isEnterprise: false,
      isMultiTenant: false,
      isLoading: false,
      isResolved: true,
    });
    mockedUseBranding.mockReturnValue({
      data: { show_badge: true, privacy_url: null },
    } as ReturnType<typeof useBranding>);
  });

  it('shows the admin entry to settings-only operators', () => {
    permissionState.manageSettings = true;
    useAuthStore.setState({
      token: 'token',
      refreshToken: null,
      expiresAt: Date.now() + 900_000,
      user: {
        id: 'settings-operator',
        username: 'settings-operator',
        email: 'settings@example.com',
        is_active: true,
        status: 'active',
        last_login_at: null,
        can_reset_password: true,
        must_change_password: false,
        created_at: '2026-01-01T00:00:00Z',
        roles: ['settings-operator'],
      },
    });

    renderAppLayout();

    expect(document.querySelector('a[href="/admin"]')).not.toBeNull();
  });

  // A multi-tenant fleet operator can hold manage_tenants alone —
  // the admin routes admit them, so the navbar entry must be discoverable too.
  it('shows the admin entry to a manage_tenants-only fleet operator in multi-tenant mode', () => {
    permissionState.manageTenants = true;
    mockedUseEdition.mockReturnValue({
      edition: 'enterprise',
      features: [],
      isEnterprise: true,
      isMultiTenant: true,
      isLoading: false,
      isResolved: true,
    });
    useAuthStore.setState({
      token: 'token',
      refreshToken: null,
      expiresAt: Date.now() + 900_000,
      user: {
        id: 'fleet-operator',
        username: 'fleet-operator',
        email: 'fleet@example.com',
        is_active: true,
        status: 'active',
        last_login_at: null,
        can_reset_password: true,
        must_change_password: false,
        created_at: '2026-01-01T00:00:00Z',
        roles: ['fleet-operator'],
      },
    });

    renderAppLayout();

    expect(document.querySelector('a[href="/admin"]')).not.toBeNull();
  });

  it('renders footer with Powered by GeoLens in community mode', () => {
    renderAppLayout();
    const footer = screen.getByRole('contentinfo');
    expect(footer).toBeInTheDocument();
    expect(footer).toHaveTextContent('Powered by GeoLens');
    expect(footer).toHaveTextContent('GitHub');
  });

  it('gives every footer link a coarse-pointer touch target', () => {
    renderAppLayout();
    const links = within(screen.getByRole('contentinfo')).getAllByRole('link');
    expect(links.length).toBeGreaterThan(1);
    for (const link of links) {
      expect(link).toHaveClass('pointer-coarse:min-h-11', 'pointer-coarse:min-w-11');
    }
  });

  it('Powered by GeoLens badge links to getgeolens.com', () => {
    renderAppLayout();
    const badge = screen.getByRole('link', { name: /powered by geolens/i });
    expect(badge).toHaveAttribute('href', 'https://getgeolens.com');
    expect(badge).toHaveAttribute('target', '_blank');
    expect(badge).toHaveAttribute('rel', 'noopener noreferrer');
  });

  it('footer links to GitHub repository with correct attributes', () => {
    renderAppLayout();
    const link = screen.getByRole('link', { name: /^github$/i });
    expect(link).toHaveAttribute('href', 'https://github.com/geolens-io/geolens');
    expect(link).toHaveAttribute('target', '_blank');
    expect(link).toHaveAttribute('rel', 'noopener noreferrer');
  });

  it('renders footer on dataset detail pages', () => {
    renderAppLayout(['/datasets/abc-123']);
    expect(screen.getByRole('contentinfo')).toBeInTheDocument();
  });

  it.each(['/stories/story-1', '/stories/story-1/edit'])('lays out %s full height, without the footer', (path) => {
    const { container } = renderAppLayout([path]);
    expect(screen.queryByRole('contentinfo')).not.toBeInTheDocument();
    expect(container.firstElementChild).toHaveClass('h-dvh');
  });

  it('hides footer on editor map builder pages', () => {
    useAuthStore.setState({
      token: 'token',
      refreshToken: null,
      expiresAt: null,
      user: {
        id: 'user-1',
        username: 'editor',
        email: 'editor@example.com',
        is_active: true,
        status: 'active',
        last_login_at: null,
        can_reset_password: true,
        must_change_password: false,
        created_at: '2026-01-01T00:00:00Z',
        roles: ['editor'],
      },
    });

    renderAppLayout(['/maps/map-1']);
    expect(screen.queryByRole('contentinfo')).not.toBeInTheDocument();
  });

  it('hides footer on authenticated map routes while user state is restoring', () => {
    useAuthStore.setState({
      token: 'token',
      refreshToken: 'refresh',
      expiresAt: Date.now() + 900_000,
      user: null,
    });

    renderAppLayout(['/maps/map-1']);
    expect(screen.queryByRole('contentinfo')).not.toBeInTheDocument();
  });

  it('hides footer and fills the viewport on anonymous map viewer pages', () => {
    const { container } = renderAppLayout(['/maps/map-1']);
    expect(screen.queryByRole('contentinfo')).not.toBeInTheDocument();
    const shell = container.firstElementChild as HTMLElement;
    expect(shell).toHaveClass('h-dvh', 'overflow-hidden');
    expect(screen.getByRole('main')).toHaveClass('min-h-0');
  });

  it('clips the shell to the viewport and gives main min-h-0 on authenticated map routes (#347 (BLDR-01))', () => {
    useAuthStore.setState({
      token: 'token',
      refreshToken: null,
      expiresAt: null,
      user: {
        id: 'user-1',
        username: 'editor',
        email: 'editor@example.com',
        is_active: true,
        status: 'active',
        last_login_at: null,
        can_reset_password: true,
        must_change_password: false,
        created_at: '2026-01-01T00:00:00Z',
        roles: ['editor'],
      },
    });

    const { container } = renderAppLayout(['/maps/map-1']);
    const shell = container.firstElementChild as HTMLElement;
    expect(shell).toHaveClass('h-dvh');
    expect(shell).toHaveClass('overflow-hidden');
    expect(shell).not.toHaveClass('min-h-screen');
    // min-h-0 breaks the flexbox min-height:auto trap so the editor panel
    // scrolls internally instead of the whole builder page.
    expect(screen.getByRole('main')).toHaveClass('min-h-0');
  });

  it('lets non-map pages grow with min-h-screen (no viewport clip)', () => {
    const { container } = renderAppLayout(['/']);
    const shell = container.firstElementChild as HTMLElement;
    expect(shell).toHaveClass('min-h-screen');
    expect(shell).not.toHaveClass('h-dvh');
    expect(shell).not.toHaveClass('overflow-hidden');
    expect(screen.getByRole('main')).not.toHaveClass('min-h-0');
  });

  it('pins the navbar with position:fixed and reserves its height on the shell (#522)', () => {
    const { container } = renderAppLayout(['/']);
    const shell = container.firstElementChild as HTMLElement;
    // Sharing the admin sidebar's viewport-fixed context is the whole point of
    // #522 (kills the macOS elastic-overscroll seam). A regression to `sticky`
    // reintroduces the drift, so guard the position class directly.
    const navbar = screen.getByRole('banner');
    expect(navbar).toHaveClass('fixed');
    expect(navbar).not.toHaveClass('sticky');
    // ...and because the navbar is out of flow, the shell must reserve its
    // height as top padding or page content hides behind it.
    expect(shell.className).toMatch(/pt-\[/);
  });

  it('renders footer links but hides Powered by GeoLens branding in enterprise mode when show_badge is false', () => {
    mockedUseEdition.mockReturnValue({
      edition: 'enterprise',
      features: ['branding'],
      isEnterprise: true,
      isMultiTenant: false,
      isLoading: false,
      isResolved: true,
    });
    mockedUseBranding.mockReturnValue({
      data: { show_badge: false, privacy_url: null },
    } as ReturnType<typeof useBranding>);
    renderAppLayout();
    const footer = screen.getByRole('contentinfo');
    expect(footer).toBeInTheDocument();
    expect(footer).not.toHaveTextContent('Powered by GeoLens');
    expect(screen.getByRole('link', { name: /^github$/i })).toBeInTheDocument();
  });

  it('shows Powered by GeoLens branding in enterprise mode when show_badge is true', () => {
    mockedUseEdition.mockReturnValue({
      edition: 'enterprise',
      features: ['branding'],
      isEnterprise: true,
      isMultiTenant: false,
      isLoading: false,
      isResolved: true,
    });
    mockedUseBranding.mockReturnValue({
      data: { show_badge: true, privacy_url: null },
    } as ReturnType<typeof useBranding>);
    renderAppLayout();
    expect(screen.getByRole('contentinfo')).toHaveTextContent('Powered by GeoLens');
  });

  it('always shows Powered by GeoLens branding in community mode regardless of branding setting', () => {
    mockedUseBranding.mockReturnValue({
      data: { show_badge: false, privacy_url: null },
    } as ReturnType<typeof useBranding>);
    renderAppLayout();
    expect(screen.getByRole('contentinfo')).toHaveTextContent('Powered by GeoLens');
  });

  it('moves focus to the main landmark when the skip link is activated', async () => {
    const user = userEvent.setup();
    renderAppLayout();

    const skipLink = screen.getByRole('link', { name: /skip to main content/i });
    const main = screen.getByRole('main');

    await user.click(skipLink);

    expect(main).toHaveFocus();
    expect(main).toHaveAttribute('id', 'main-content');
    expect(main).toHaveAttribute('tabindex', '-1');
  });
});
