/** A refused save names and marks its field on the General, Auth, Storage and Network tabs. */
import type { ComponentType } from 'react';
import userEvent from '@testing-library/user-event';
import { render, screen, waitFor } from '@/test/test-utils';
import { ApiError } from '@/api/client';
import { createOAuthProvider, type SettingItem } from '@/api/settings';
import { SettingsAuthTab } from '../SettingsAuthTab';
import { SettingsGeneralTab } from '../SettingsGeneralTab';
import { SettingsNetworkTab } from '../SettingsNetworkTab';
import { SettingsStorageTab } from '../SettingsStorageTab';

vi.mock('@/api/settings', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/api/settings')>(),
  listOAuthProviders: vi.fn().mockResolvedValue([]),
  createOAuthProvider: vi.fn(),
  getNotificationStatus: vi.fn().mockResolvedValue({
    notifications_enabled: true, smtp_configured: true, webhook_configured: false,
  }),
}));
vi.mock('@/api/edition', () => ({
  fetchEdition: vi.fn().mockResolvedValue({ edition: 'community', features: [] }),
}));
vi.mock('@/hooks/use-permissions', () => ({ usePermissions: () => ({ can: () => false }) }));
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

function refusal(errors: unknown[]): ApiError {
  const error = new ApiError('The submitted values are invalid.', 422);
  error.fieldErrors = errors;
  return error;
}

type Tab = ComponentType<Parameters<typeof SettingsGeneralTab>[0]>;

const props = {
  settings: [] as SettingItem[], envOnly: false, onSave: vi.fn(), onReset: vi.fn(), isSaving: false,
};

describe('settings tabs after a refused save', () => {
  it.each<[string, Tab, string, unknown, string]>([
    ['banner_text', SettingsGeneralTab, 'Site Banner Text', { type: 'string_too_long', ctx: { max_length: 500 } }, 'Site Banner Text must contain at most 500 characters.'],
    ['public_app_url', SettingsGeneralTab, 'Public App URL', { type: 'value_error', ctx: {} }, 'Public App URL has an invalid value.'],
    ['public_api_url', SettingsGeneralTab, 'Public API URL', { type: 'value_error', ctx: {} }, 'Public API URL has an invalid value.'],
    ['privacy_url', SettingsGeneralTab, 'Privacy Policy URL', { type: 'value_error', ctx: {} }, 'Privacy Policy URL has an invalid value.'],
    ['login_rate_limit', SettingsAuthTab, 'Login Rate Limit (per minute)', { type: 'less_than_equal', ctx: { le: 1000 } }, 'Login Rate Limit (per minute) must be at most 1000.'],
    ['access_token_expire_minutes', SettingsAuthTab, 'Access Token Lifetime (minutes)', { type: 'greater_than_equal', ctx: { ge: 1 } }, 'Access Token Lifetime (minutes) must be at least 1.'],
    ['refresh_token_expire_days', SettingsAuthTab, 'Session idle timeout (days)', { type: 'greater_than_equal', ctx: { ge: 1 } }, 'Session idle timeout (days) must be at least 1.'],
    ['allowed_email_domains', SettingsAuthTab, 'Allowed Email Domains', { type: 'value_error', ctx: {} }, 'Allowed Email Domains has an invalid value.'],
    ['upload_max_size_mb', SettingsStorageTab, 'Maximum file size (MB)', { type: 'less_than_equal', ctx: { le: 10000 } }, 'Maximum file size (MB) must be at most 10000.'],
    ['upload_allowed_extensions', SettingsStorageTab, 'Allowed extensions', { type: 'value_error', ctx: {} }, 'Allowed extensions has an invalid value.'],
    ['tile_cache_ttl', SettingsStorageTab, 'Tile Cache TTL (seconds)', { type: 'less_than_equal', ctx: { le: 86400 } }, 'Tile Cache TTL (seconds) must be at most 86400.'],
    ['cors_allowed_origins', SettingsNetworkTab, 'CORS Allowed Origins', { type: 'value_error', ctx: {} }, 'CORS Allowed Origins has an invalid value.'],
    ['global_rate_limit', SettingsNetworkTab, 'Global Rate Limit (per second)', { type: 'less_than_equal', ctx: { le: 1000 } }, 'Global Rate Limit (per second) must be at most 1000.'],
  ])('marks %s, says why and focuses it', (key, Tab, label, entry, message) => {
    render(<Tab {...props} saveFailed saveError={refusal([{ loc: ['body', 'settings', key], ...(entry as object) }])} />);

    const input = screen.getByLabelText(label);
    expect(input).toHaveAttribute('aria-invalid', 'true');
    expect(input).toHaveAccessibleDescription(expect.stringContaining(message));
    expect(input).toHaveFocus();
  });
});

describe('sign-in provider form after a refused save', () => {
  it('marks the fields the server names, and forgets them when it is opened again', async () => {
    const user = userEvent.setup();
    vi.mocked(createOAuthProvider).mockRejectedValue(refusal([
      { loc: ['body', 'slug'], type: 'string_pattern_mismatch', ctx: {} },
      { loc: ['body', 'discovery_url'], type: 'value_error', ctx: {} },
    ]));
    render(<SettingsAuthTab {...props} />);

    await user.click(await screen.findByRole('button', { name: 'Add Provider' }));
    await user.type(screen.getByLabelText('Client ID'), 'client');
    await user.type(screen.getByLabelText('Client Secret'), 'placeholder');
    await user.click(screen.getByRole('button', { name: 'Create Provider' }));

    const slug = await screen.findByLabelText('Slug');
    await waitFor(() => expect(slug).toHaveAccessibleDescription('Slug has an invalid value.'));
    expect(slug).toHaveFocus();
    expect(screen.getByLabelText('Discovery URL')).toHaveAttribute('aria-invalid', 'true');
    expect(screen.getByLabelText('Client ID')).not.toHaveAttribute('aria-invalid');

    await user.click(screen.getByRole('button', { name: 'Cancel' }));
    await user.click(screen.getByRole('button', { name: 'Add Provider' }));
    expect(screen.getByLabelText('Slug')).not.toHaveAttribute('aria-invalid');
  });
});
