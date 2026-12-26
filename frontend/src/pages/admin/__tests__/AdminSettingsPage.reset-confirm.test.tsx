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
  useApiKeyStatus: () => ({ data: undefined }),
  useNotificationStatus: () => ({ data: undefined }),
  useTileConfig: () => ({ data: undefined }),
  useSendTestNotification: () => ({ mutate: vi.fn(), isPending: false }),
  useDetectEmbeddingDims: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock('react-router', async () => ({
  ...(await vi.importActual<typeof import('react-router')>('react-router')),
  useParams: () => ({ tab: hoisted.tab }),
}));

const setting = (key: string, value: unknown, default_value: unknown = null) =>
  ({ key, value, default_value, source: 'overridden', label: key });

describe('AdminSettingsPage reset confirmation', () => {
  beforeEach(() => hoisted.reset.mockClear());

  it.each([
    ['permissions', setting('role_permissions', { admin: {} }), 'Reset to Defaults', /every role gets its default permissions/i],
    ['map', setting('basemaps', []), 'Reset', /removes all custom basemaps/i],
    ['general', setting('restrict_public_visibility', true), 'Reset', /make datasets and maps public/i],
    ['network', setting('cors_allowed_origins', ['https://a.example']), 'Reset', /Websites on those origins can no longer call the API/i],
    ['network', setting('story_frame_hosts', ['a.example']), 'Reset', /removes every approved site/i],
    ['storage', setting('upload_allowed_extensions', '.csv'), 'Reset', /File types you left out may be accepted again/i],
    ['storage', setting('previous_versions_kept', 9), 'Reset', /deletes the versions above it/i],
    ['ai', setting('ai_send_sample_values', false), 'Reset', /send sample values from your data/i],
    ['general', setting('public_app_url', 'https://maps.example'), 'Reset', /share links, embeds and API links/i],
    ['general', setting('public_api_url', 'https://api.example'), 'Reset', /share links, embeds and API links/i],
    ['ai', setting('llm_provider', 'openai'), 'Reset', /go to a different service/i],
    ['ai', setting('openai_base_url', 'https://ai.example/v1'), 'Reset', /go to a different service/i],
    ['ai', setting('embedding_base_url', 'https://ai.example/v1'), 'Reset', /go to a different service/i],
    ['auth', setting('login_rate_limit', 30), 'Reset', /let more requests through, or refuse people/i],
    ['network', setting('global_rate_limit', 30), 'Reset', /let more requests through, or refuse people/i],
    ['network', setting('semantic_search_rate_limit', 30), 'Reset', /let more requests through, or refuse people/i],
    ['network', setting('basemap_proxy_rate_limit', 30), 'Reset', /let more requests through, or refuse people/i],
    ['ai', setting('ai_enabled', false), 'Reset', /lift a limit or a rule/i],
    ['general', setting('require_metadata_for_publish', true), 'Reset', /lift a limit or a rule/i],
    ['storage', setting('max_storage_bytes_per_user', 1024), 'Reset', /lift a limit or a rule/i],
    ['storage', setting('max_datasets_per_user', 5), 'Reset', /lift a limit or a rule/i],
    ['storage', setting('max_story_image_mb_per_user', 5), 'Reset', /lift a limit or a rule/i],
    ['ai', setting('max_ai_tokens_per_user_per_day', 5), 'Reset', /lift a limit or a rule/i],
  ])('%s: sends the reset only after it is confirmed', async (tab, item, button, warning) => {
    const user = userEvent.setup();
    hoisted.tab = tab;
    // The OpenAI address field shows only with that provider selected.
    hoisted.settings = [item, { key: 'llm_provider', value: 'openai_compatible', source: 'default' }]
      .filter((entry, index) => index === 0 || entry.key !== item.key);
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

  it.each([
    ['storage', setting('previous_versions_kept', 9, 3), 'Now: 9. Default: 3.'],
    ['ai', setting('ai_send_sample_values', false, true), 'Now: off. Default: on.'],
    ['storage', setting('max_datasets_per_user', 5, 0), 'Now: 5. Default: no limit.'],
    ['storage', setting('max_storage_bytes_per_user', 1024 ** 3, 0), 'Now: 1 GB. Default: no limit.'],
  ])('%s: names the present value and the default', async (tab, item, values) => {
    const user = userEvent.setup();
    hoisted.tab = tab;
    hoisted.settings = [item];
    render(<AdminSettingsPage />);

    await user.click(screen.getByRole('button', { name: 'Reset' }));
    expect((await screen.findByRole('alertdialog'))).toHaveAccessibleDescription(expect.stringContaining(values));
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
