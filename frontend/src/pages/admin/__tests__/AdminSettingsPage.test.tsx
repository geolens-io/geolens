import { act, render, screen, waitFor } from '@/test/test-utils';
import userEvent from '@testing-library/user-event';
import { Route, Routes } from 'react-router';
import { AdminSettingsPage } from '@/pages/admin/AdminSettingsPage';
import { getAllSettings, resetSettings } from '@/api/settings';

vi.mock('@/api/settings', () => ({ getAllSettings: vi.fn(), resetSettings: vi.fn() }));

// AdminSettingsPage composes 8 SettingsXxxTab components on top of TanStack
// Query hooks for live config + a router-driven `:tab` param.  Each tab is
// covered by its own component test. General exercises the draft lifecycle
// across route changes.
vi.mock('@/components/admin/settings/EnvOnlyBanner', () => ({
  EnvOnlyBanner: () => <div data-testid="env-only-banner" />,
}));

vi.mock('@/components/admin/settings/SettingsAuthTab', () => ({
  SettingsAuthTab: () => <div data-testid="settings-auth-tab" />,
}));

vi.mock('@/components/admin/settings/SettingsAITab', () => ({
  SettingsAITab: () => <div data-testid="settings-ai-tab" />,
}));

vi.mock('@/components/admin/settings/SettingsNetworkTab', () => ({
  SettingsNetworkTab: () => <div data-testid="settings-network-tab" />,
}));

vi.mock('@/components/admin/settings/SettingsStorageTab', () => ({
  SettingsStorageTab: () => <div data-testid="settings-storage-tab" />,
}));

vi.mock('@/components/admin/settings/SettingsMapTab', () => ({
  SettingsMapTab: () => <div data-testid="settings-map-tab" />,
}));

vi.mock('@/components/admin/settings/SettingsPermissionsTab', () => ({
  SettingsPermissionsTab: () => <div data-testid="settings-permissions-tab" />,
}));

vi.mock('@/components/admin/settings/SettingsAppearanceTab', () => ({
  SettingsAppearanceTab: () => <div data-testid="settings-appearance-tab" />,
}));

vi.mock('@/hooks/use-document-title', () => ({
  useDocumentTitle: vi.fn(),
}));

vi.mock('@/hooks/use-unsaved-guard', () => ({
  useUnsavedGuard: () => ({ state: 'unblocked', proceed: vi.fn(), reset: vi.fn() }),
}));

const mockUseEdition = vi.fn();
vi.mock('@/hooks/use-edition', () => ({
  useEdition: () => mockUseEdition(),
}));

const mockUseAllSettings = vi.fn();
const mockUseConfigMode = vi.fn();
const mockUseUpdateSettings = vi.fn();
const mockUseResetSettings = vi.fn();

vi.mock('@/hooks/use-settings', () => ({
  useAllSettings: () => mockUseAllSettings(),
  useConfigMode: () => mockUseConfigMode(),
  useUpdateSettings: () => mockUseUpdateSettings(),
  useResetSettings: () => mockUseResetSettings(),
}));

const mockUseParams = vi.fn();
vi.mock('react-router', async () => {
  const actual = await vi.importActual<typeof import('react-router')>('react-router');
  return {
    ...actual,
    useParams: () => mockUseParams(),
  };
});

describe('AdminSettingsPage', () => {
  beforeEach(() => {
    mockUseAllSettings.mockReset();
    mockUseConfigMode.mockReset();
    mockUseUpdateSettings.mockReset();
    mockUseResetSettings.mockReset();
    mockUseParams.mockReset();

    mockUseConfigMode.mockReturnValue({ data: { env_only: false } });
    mockUseUpdateSettings.mockReturnValue({ mutate: vi.fn(), reset: vi.fn(), isPending: false });
    mockUseResetSettings.mockReturnValue({ mutate: vi.fn(), isPending: false });
    mockUseEdition.mockReturnValue({ isEnterprise: false });
  });

  it('renders the active tab from the route param when settings are loaded', () => {
    mockUseParams.mockReturnValue({ tab: 'general' });
    mockUseAllSettings.mockReturnValue({
      data: { env_only: false, tabs: { general: [] } },
      isLoading: false,
      isError: false,
    });

    render(<AdminSettingsPage />);

    expect(screen.getByLabelText('Site Banner Text')).toBeInTheDocument();
    expect(screen.getByRole('heading', { level: 1 })).toBeInTheDocument();
    expect(screen.getByTestId('env-only-banner')).toBeInTheDocument();
  });

  it.each([
    { phase: 'request', repeat: false },
    { phase: 'refetch', repeat: false },
    { phase: 'request', repeat: true },
    { phase: 'refetch', repeat: true },
  ])('keeps new edits after returning to General during the reset $phase (repeat click: $repeat)', async ({ phase, repeat }) => {
    const user = userEvent.setup();
    const banner = { key: 'banner_text', value: 'Old', source: 'overridden', label: 'Banner' };
    mockUseParams.mockReturnValue({ tab: 'general' });
    mockUseAllSettings.mockReturnValue({ data: { tabs: { general: [banner] } }, dataUpdatedAt: 1 });
    let finishReset!: () => void;
    let failDuplicate: (() => void) | undefined;
    const mutateAsync = vi.fn()
      .mockImplementationOnce(() => new Promise<void>((resolve) => { finishReset = resolve; }))
      .mockImplementationOnce(() => new Promise<void>((_, reject) => {
        failDuplicate = () => reject(new Error('Reset failed'));
      }));
    mockUseResetSettings.mockReturnValue({ mutateAsync });
    const { rerender } = render(<AdminSettingsPage />);
    await user.click(screen.getByRole('button', { name: /reset/i }));
    mockUseParams.mockReturnValue({ tab: 'auth' });
    rerender(<AdminSettingsPage />);
    expect(screen.queryByLabelText('Site Banner Text')).not.toBeInTheDocument();
    if (phase === 'refetch') await act(async () => finishReset());

    mockUseParams.mockReturnValue({ tab: 'general' });
    rerender(<AdminSettingsPage />);
    if (repeat) await user.click(screen.getByRole('button', { name: /reset/i }));
    const input = screen.getByLabelText('Site Banner Text');
    await user.clear(input);
    await user.type(input, 'New');
    if (failDuplicate) await act(async () => failDuplicate?.());
    if (phase !== 'refetch') await act(async () => finishReset());
    mockUseAllSettings.mockReturnValue({
      data: { tabs: { general: [{ ...banner, source: 'default', value: '' }] } },
      dataUpdatedAt: 2,
    });
    rerender(<AdminSettingsPage />);
    expect(input).toHaveValue('New');
    expect(screen.getByRole('button', { name: 'Save' })).toBeEnabled();
    expect(mutateAsync).toHaveBeenCalledTimes(1);
  });

  it.each(['before', 'during'])('retries a failed reset refresh and keeps edits made %s the retry', async (when) => {
    const user = userEvent.setup();
    const hooks = await vi.importActual<typeof import('@/hooks/use-settings')>('@/hooks/use-settings');
    mockUseAllSettings.mockImplementation(hooks.useAllSettings);
    mockUseResetSettings.mockImplementation(hooks.useResetSettings);
    mockUseParams.mockReturnValue({ tab: 'general' });
    const banner = { key: 'banner_text', label: 'Banner' };
    const defaults = { env_only: false, tabs: { general: [{ ...banner, value: '', source: 'default' as const }] } };
    let finishRetry!: () => void;
    vi.mocked(getAllSettings).mockReset()
      .mockResolvedValueOnce({ env_only: false, tabs: { general: [{ ...banner, value: 'Old', source: 'overridden' }] } })
      .mockRejectedValueOnce(new Error('Refresh failed'))
      .mockImplementationOnce(() => new Promise((resolve) => { finishRetry = () => resolve(defaults); }));
    vi.mocked(resetSettings).mockReset().mockResolvedValue(defaults);
    const { rerender } = render(<AdminSettingsPage />);
    await user.click(await screen.findByRole('button', { name: /reset/i }));
    await waitFor(() => expect(getAllSettings).toHaveBeenCalledTimes(2));
    mockUseParams.mockReturnValue({ tab: 'auth' });
    rerender(<AdminSettingsPage />);
    mockUseParams.mockReturnValue({ tab: 'general' });
    rerender(<AdminSettingsPage />);

    const input = screen.getByLabelText('Site Banner Text');
    if (when === 'before') await user.type(input, ' edit');
    await user.click(screen.getByRole('button', { name: /reset/i }));
    if (when === 'during') await user.type(input, ' edit');
    await user.click(screen.getByRole('button', { name: /reset/i }));
    expect(getAllSettings).toHaveBeenCalledTimes(3);
    await act(async () => finishRetry());
    await waitFor(() => expect(screen.queryByRole('button', { name: /reset/i })).not.toBeInTheDocument());
    expect(resetSettings).toHaveBeenCalledTimes(1);
    expect(input).toHaveValue('Old edit');
    expect(screen.getByRole('button', { name: 'Save' })).toBeEnabled();
  });

  it('renders skeletons while settings are loading', () => {
    mockUseParams.mockReturnValue({ tab: 'general' });
    mockUseAllSettings.mockReturnValue({
      data: undefined,
      isLoading: true,
      isError: false,
    });

    const { container } = render(<AdminSettingsPage />);

    expect(screen.getByRole('heading', { level: 1 })).toBeInTheDocument();
    // Tab content not yet rendered
    expect(screen.queryByLabelText('Site Banner Text')).not.toBeInTheDocument();
    // Skeleton primitives carry the data-slot="skeleton" attribute from shadcn
    expect(container.querySelectorAll('[data-slot="skeleton"]').length).toBeGreaterThan(0);
  });

  it('renders the load-failure banner when settings query errors', () => {
    mockUseParams.mockReturnValue({ tab: 'general' });
    mockUseAllSettings.mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: true,
      error: new Error('boom'),
    });

    render(<AdminSettingsPage />);

    expect(screen.getByRole('heading', { level: 1 })).toBeInTheDocument();
    // Tab content not rendered on error
    expect(screen.queryByLabelText('Site Banner Text')).not.toBeInTheDocument();
  });

  it('keeps the tab mounted when a background refetch fails and settings are cached', () => {
    mockUseParams.mockReturnValue({ tab: 'general' });
    mockUseAllSettings.mockReturnValue({
      data: { env_only: false, tabs: { general: [] } },
      isLoading: false,
      isError: true,
      error: new Error('boom'),
    });

    render(<AdminSettingsPage />);

    expect(screen.getByLabelText('Site Banner Text')).toBeInTheDocument();
  });

  // The appearance tab's edition gate lives here (visibleTabs
  // excludes 'appearance' unless isEnterprise). Both edition directions are
  // pinned below because e2e can only ever observe one of them — the stack
  // under test has a single edition. App.tsx has no static appearance→map
  // redirect that would outrank `admin/settings/:tab` and keep this gate from
  // ever seeing the URL; these two cases are what the route delegates to.
  describe('appearance tab edition gating (#828)', () => {
    function renderAppearanceRoute() {
      mockUseParams.mockReturnValue({ tab: 'appearance' });
      return render(
        <Routes>
          <Route path="/admin/settings/general" element={<div data-testid="redirect-target-general" />} />
          <Route path="/admin/settings/:tab" element={<AdminSettingsPage />} />
        </Routes>,
        { route: '/admin/settings/appearance' },
      );
    }

    it('enterprise: renders the appearance tab for tab=appearance', () => {
      mockUseEdition.mockReturnValue({ isEnterprise: true });
      mockUseAllSettings.mockReturnValue({
        data: { env_only: false, tabs: { appearance: [] } },
        isLoading: false,
        isError: false,
      });

      renderAppearanceRoute();

      expect(screen.getByTestId('settings-appearance-tab')).toBeInTheDocument();
      expect(screen.queryByTestId('redirect-target-general')).not.toBeInTheDocument();
    });

    it('community: redirects tab=appearance to the general settings route', () => {
      mockUseEdition.mockReturnValue({ isEnterprise: false });
      mockUseAllSettings.mockReturnValue({
        data: { env_only: false, tabs: { appearance: [] } },
        isLoading: false,
        isError: false,
      });

      renderAppearanceRoute();

      expect(screen.getByTestId('redirect-target-general')).toBeInTheDocument();
      expect(screen.queryByTestId('settings-appearance-tab')).not.toBeInTheDocument();
    });
  });
});
