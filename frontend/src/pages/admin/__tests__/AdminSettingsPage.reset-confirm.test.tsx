/** Resets that lose entered values or loosen a rule ask before they are sent. */
import { render, screen, waitFor, within } from '@/test/test-utils';
import userEvent from '@testing-library/user-event';
import { AdminSettingsPage } from '@/pages/admin/AdminSettingsPage';

const hoisted = vi.hoisted(() => ({
  tab: 'permissions',
  settings: [] as unknown[],
  reset: vi.fn((_keys: string[]) => Promise.resolve()),
}));

vi.mock('@/components/admin/settings/EnvOnlyBanner', () => ({ EnvOnlyBanner: () => null }));
vi.mock('@/hooks/use-unsaved-guard', () => ({ useUnsavedGuard: () => ({ state: 'unblocked' }) }));
vi.mock('@/hooks/use-edition', () => ({ useEdition: () => ({ isEnterprise: false }) }));
vi.mock('@/hooks/use-settings', () => ({
  useAllSettings: () => ({ data: { tabs: { [hoisted.tab]: hoisted.settings } }, dataUpdatedAt: 1 }),
  useConfigMode: () => ({ data: { env_only: false } }),
  useUpdateSettings: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useResetSettings: () => ({ mutateAsync: hoisted.reset }),
}));
vi.mock('react-router', async () => ({
  ...(await vi.importActual<typeof import('react-router')>('react-router')),
  useParams: () => ({ tab: hoisted.tab }),
}));

const setting = (key: string, value: unknown) => ({ key, value, source: 'overridden', label: key });

describe('AdminSettingsPage reset confirmation', () => {
  beforeEach(() => hoisted.reset.mockClear());

  it.each([
    ['permissions', setting('role_permissions', { admin: {} }), 'Reset to Defaults', /every role gets its default permissions/i],
    ['map', setting('basemaps', []), 'Reset', /removes all custom basemaps/i],
    ['general', setting('restrict_public_visibility', true), 'Reset', /make datasets and maps public/i],
  ])('%s: sends the reset only after it is confirmed', async (tab, item, button, warning) => {
    const user = userEvent.setup();
    hoisted.tab = tab;
    hoisted.settings = [item];
    render(<AdminSettingsPage />);

    await user.click(screen.getByRole('button', { name: button }));
    const dialog = await screen.findByRole('alertdialog');
    expect(within(dialog).getByText(warning)).toBeInTheDocument();
    await user.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument());
    expect(hoisted.reset).not.toHaveBeenCalled();

    await user.click(screen.getByRole('button', { name: button }));
    await user.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Reset' }));
    await waitFor(() => expect(hoisted.reset).toHaveBeenCalledExactlyOnceWith([item.key]));
  });

  it('sends the reset of a plain setting at once', async () => {
    const user = userEvent.setup();
    hoisted.tab = 'general';
    hoisted.settings = [setting('log_level', 'DEBUG')];
    render(<AdminSettingsPage />);

    await user.click(screen.getByRole('button', { name: 'Reset' }));
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
    expect(hoisted.reset).toHaveBeenCalledExactlyOnceWith(['log_level']);
  });
});
