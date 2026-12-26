import { act } from '@testing-library/react';
import { fireEvent, render, screen, waitFor, within } from '@/test/test-utils';
import { createDatasetApiKey, listDatasetApiKeys, revokeDatasetApiKey } from '@/api/datasets';
import { useAuthStore } from '@/stores/auth-store';
import { DatasetWriteKeys } from '../DatasetWriteKeys';
import type { ApiKeyCreateResponse, DatasetApiKeyResponse, UserResponse } from '@/types/api';

vi.mock('@/api/datasets', () => ({
  listDatasetApiKeys: vi.fn(),
  createDatasetApiKey: vi.fn(),
  revokeDatasetApiKey: vi.fn(),
}));

vi.mock('sonner', () => ({
  toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn() },
}));

const mockList = vi.mocked(listDatasetApiKeys);
const mockCreate = vi.mocked(createDatasetApiKey);
const mockRevoke = vi.mocked(revokeDatasetApiKey);

const DAY_MS = 24 * 60 * 60 * 1000;

function makeKey(overrides: Partial<DatasetApiKeyResponse> = {}): DatasetApiKeyResponse {
  return {
    id: 'key-1',
    name: 'Survey webhook',
    fingerprint: 'abcdefgh…wxyz',
    is_active: true,
    expires_at: new Date(Date.now() + 30 * DAY_MS).toISOString(),
    scope: 'dataset_write',
    dataset_id: 'ds-1',
    created_at: '2026-10-01T00:00:00Z',
    last_used_at: null,
    user_id: 'me',
    username: 'owner',
    ...overrides,
  };
}

describe('DatasetWriteKeys', () => {
  beforeEach(() => {
    mockList.mockReset();
    mockCreate.mockReset();
    mockRevoke.mockReset();
    useAuthStore.setState({ user: { id: 'me' } as UserResponse });
  });

  it('lists this dataset’s keys and marks an expired one', async () => {
    mockList.mockResolvedValue([
      makeKey(),
      makeKey({
        id: 'key-2',
        name: 'Old import',
        expires_at: new Date(Date.now() - DAY_MS).toISOString(),
      }),
    ]);
    render(<DatasetWriteKeys datasetId="ds-1" canCreate />);

    expect(await screen.findByText('Survey webhook')).toBeInTheDocument();
    expect(mockList).toHaveBeenCalledWith('ds-1');
    const old = screen.getByText('Old import').closest('li') as HTMLElement;
    expect(within(old).getByText('Expired')).toBeInTheDocument();
    const current = screen.getByText('Survey webhook').closest('li') as HTMLElement;
    expect(within(current).queryByText('Expired')).not.toBeInTheDocument();
    expect(within(current).getByText(/^Expires /)).toBeInTheDocument();
  });

  it('shows a key the account change stopped, not its expiry', async () => {
    mockList.mockResolvedValue([makeKey({ stopped_reason: 'account_changed' })]);
    render(<DatasetWriteKeys datasetId="ds-1" canCreate />);

    const row = (await screen.findByText('Survey webhook')).closest('li') as HTMLElement;
    expect(within(row).getByText('Stopped')).toBeInTheDocument();
    expect(within(row).getByText(/^This key stopped working when/)).toBeInTheDocument();
    expect(within(row).queryByText(/^Expires /)).not.toBeInTheDocument();
  });

  it("shows that someone else's key stopped without the reason", async () => {
    mockList.mockResolvedValue([makeKey({ stopped_reason: 'withheld' })]);
    render(<DatasetWriteKeys datasetId="ds-1" canCreate />);

    const row = (await screen.findByText('Survey webhook')).closest('li') as HTMLElement;
    expect(within(row).getByText('Stopped')).toBeInTheDocument();
    expect(within(row).getByText(/^This key no longer works\. Only the person who made it/)).toBeInTheDocument();
  });

  it('marks a key expired when its expiry passes while the card is open', async () => {
    vi.useFakeTimers({ toFake: ['Date', 'setTimeout', 'clearTimeout'], shouldAdvanceTime: true });
    try {
      vi.setSystemTime(new Date('2026-01-10T12:00:00Z'));
      mockList.mockResolvedValue([makeKey({ expires_at: '2026-01-10T12:01:00Z' })]);
      render(<DatasetWriteKeys datasetId="ds-1" canCreate />);
      const row = (await screen.findByText('Survey webhook')).closest('li') as HTMLElement;
      expect(within(row).queryByText('Expired')).not.toBeInTheDocument();

      act(() => {
        vi.advanceTimersByTime(61_000);
      });

      expect(within(row).getByText('Expired')).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it('wraps the fingerprint and badges below a key name at phone width', async () => {
    mockList.mockResolvedValue([makeKey()]);
    render(<DatasetWriteKeys datasetId="ds-1" canCreate />);

    const name = await screen.findByText('Survey webhook');
    expect(name).toHaveClass('min-w-0', 'max-w-full', 'truncate');
    expect(name.parentElement).toHaveClass('flex-wrap');
  });

  it('lists and revokes without offering creation when the caller cannot mint', async () => {
    mockList.mockResolvedValue([
      makeKey({ id: 'key-admin', name: 'Admin import', user_id: 'admin-id', username: 'admin' }),
    ]);
    render(<DatasetWriteKeys datasetId="ds-1" canCreate={false} />);

    const row = (await screen.findByText('Admin import')).closest('li') as HTMLElement;
    expect(within(row).getByRole('button', { name: 'Revoke Admin import' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Create write key' })).not.toBeInTheDocument();
    expect(
      screen.getByText(/Creating one needs editing rights on a dataset with a geometry column/),
    ).toBeInTheDocument();
  });

  it('describes both kinds of key', async () => {
    mockList.mockResolvedValue([]);
    render(<DatasetWriteKeys datasetId="ds-1" canCreate />);
    expect(await screen.findByText(/An add-only key can only add features\./)).toBeInTheDocument();
    expect(screen.getByText(/A write key reads and writes this dataset's features/)).toBeInTheDocument();
  });

  it('says so when the dataset has no keys', async () => {
    mockList.mockResolvedValue([]);
    render(<DatasetWriteKeys datasetId="ds-1" canCreate />);
    expect(await screen.findByText('No write keys for this dataset.')).toBeInTheDocument();
  });

  it('mints a key with the chosen expiry and shows the secret once', async () => {
    mockList.mockResolvedValue([]);
    const created: ApiKeyCreateResponse = {
      ...makeKey(),
      key: 'raw-secret-value',
      fingerprint: 'raw-secr…alue',
    };
    mockCreate.mockResolvedValue(created);
    render(<DatasetWriteKeys datasetId="ds-1" canCreate />);

    fireEvent.click(await screen.findByRole('button', { name: 'Create write key' }));
    fireEvent.change(screen.getByLabelText('Key name'), { target: { value: '  Survey webhook ' } });
    const before = Date.now();
    fireEvent.click(screen.getByRole('button', { name: 'Create' }));

    await waitFor(() => expect(mockCreate).toHaveBeenCalledTimes(1));
    const [datasetId, body] = mockCreate.mock.calls[0];
    expect(datasetId).toBe('ds-1');
    expect(body.name).toBe('Survey webhook');
    expect(body.scope).toBe('dataset_write');
    // The default is 90 days, and never past the server's 365-day cap.
    const expiresIn = new Date(body.expires_at).getTime() - before;
    expect(expiresIn).toBeGreaterThan(89 * DAY_MS);
    expect(expiresIn).toBeLessThanOrEqual(90 * DAY_MS);
    expect(await screen.findByText('raw-secret-value')).toBeInTheDocument();
  });

  it('mints an append-only key when that option is checked', async () => {
    mockList.mockResolvedValue([]);
    const created: ApiKeyCreateResponse = {
      ...makeKey({ scope: 'dataset_append' }),
      key: 'raw-secret-value',
      fingerprint: 'raw-secr…alue',
    };
    mockCreate.mockResolvedValue(created);
    render(<DatasetWriteKeys datasetId="ds-1" canCreate />);

    fireEvent.click(await screen.findByRole('button', { name: 'Create write key' }));
    fireEvent.change(screen.getByLabelText('Key name'), { target: { value: 'Tracker' } });
    const appendOnly = screen.getByRole('checkbox', { name: 'Add features only' });
    expect(appendOnly).toHaveAccessibleDescription("The key can't read, change or delete features.");
    expect(appendOnly).not.toBeChecked();
    fireEvent.click(appendOnly);
    fireEvent.click(screen.getByRole('button', { name: 'Create' }));

    await waitFor(() => expect(mockCreate).toHaveBeenCalledTimes(1));
    expect(mockCreate.mock.calls[0][1]).toMatchObject({ name: 'Tracker', scope: 'dataset_append' });
  });

  it('shows what each key may do', async () => {
    mockList.mockResolvedValue([
      makeKey(),
      makeKey({ id: 'key-2', name: 'Tracker', scope: 'dataset_append' }),
    ]);
    render(<DatasetWriteKeys datasetId="ds-1" canCreate />);

    const tracker = (await screen.findByText('Tracker')).closest('li') as HTMLElement;
    expect(within(tracker).getByText('Add only')).toBeInTheDocument();
    const webhook = screen.getByText('Survey webhook').closest('li') as HTMLElement;
    expect(within(webhook).queryByText('Add only')).not.toBeInTheDocument();
  });

  it('revokes a key after confirmation', async () => {
    mockList.mockResolvedValue([makeKey()]);
    mockRevoke.mockResolvedValue(undefined);
    render(<DatasetWriteKeys datasetId="ds-1" canCreate />);

    fireEvent.click(await screen.findByRole('button', { name: 'Revoke Survey webhook' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Revoke' }));
    await waitFor(() => expect(mockRevoke).toHaveBeenCalledWith('ds-1', 'key-1'));
  });

  it('says "Last used" only for a key that was used', async () => {
    mockList.mockResolvedValue([
      makeKey(),
      makeKey({ id: 'key-2', name: 'Nightly sync', last_used_at: new Date().toISOString() }),
    ]);
    render(<DatasetWriteKeys datasetId="ds-1" canCreate />);

    const used = (await screen.findByText('Nightly sync')).closest('li') as HTMLElement;
    expect(used).toHaveTextContent(/Last used/);
    const unused = screen.getByText('Survey webhook').closest('li') as HTMLElement;
    expect(unused).toHaveTextContent(/Never used/);
    expect(unused).not.toHaveTextContent(/Last used/);
  });

  it('names the creator of a key someone else made', async () => {
    mockList.mockResolvedValue([
      makeKey(),
      makeKey({ id: 'key-2', name: 'Admin import', user_id: 'admin-id', username: 'admin' }),
    ]);
    render(<DatasetWriteKeys datasetId="ds-1" canCreate />);

    const theirs = (await screen.findByText('Admin import')).closest('li') as HTMLElement;
    expect(within(theirs).getByText(/Created by admin/)).toBeInTheDocument();
    const mine = screen.getByText('Survey webhook').closest('li') as HTMLElement;
    expect(within(mine).queryByText(/Created by/)).not.toBeInTheDocument();
  });
});
