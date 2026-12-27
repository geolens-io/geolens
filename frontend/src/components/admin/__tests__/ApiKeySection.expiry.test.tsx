import userEvent from '@testing-library/user-event';
import { act } from '@testing-library/react';
import { render, screen } from '@/test/test-utils';
import { ApiKeySection } from '../ApiKeySection';
import type { ApiKeyResponse } from '@/types/api';

const { mockUseApiKeys, mockCreate } = vi.hoisted(() => ({
  mockUseApiKeys: vi.fn(),
  mockCreate: vi.fn(),
}));

vi.mock('@/hooks/use-admin', () => ({
  useApiKeys: (...args: unknown[]) => mockUseApiKeys(...args),
  useCreateApiKey: () => ({ mutateAsync: mockCreate, error: null, isPending: false }),
  useRevokeApiKey: () => ({ mutateAsync: vi.fn(), error: null, isPending: false }),
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

vi.mock('@/lib/format', () => ({
  formatDate: () => '2026-01-01',
}));

function makeKey(overrides: Partial<ApiKeyResponse> = {}): ApiKeyResponse {
  return {
    id: 'k1',
    user_id: 'u1',
    name: 'ci',
    fingerprint: null,
    is_active: true,
    expires_at: null,
    scope: 'full',
    created_at: '2026-08-01T00:00:00Z',
    last_used_at: null,
    ...overrides,
  };
}

function listing(keys: ApiKeyResponse[]) {
  mockUseApiKeys.mockReturnValue({ items: keys, total: keys.length, isLoading: false, hasMore: false });
}

// Radix Select needs these in jsdom.
beforeAll(() => {
  Element.prototype.hasPointerCapture = vi.fn();
  Element.prototype.releasePointerCapture = vi.fn();
  Element.prototype.scrollIntoView = vi.fn();
});

describe('ApiKeySection expiry', () => {
  beforeEach(() => {
    mockCreate.mockReset();
    listing([]);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('sends an expires_at one year out when the 1 year preset is chosen', async () => {
    const user = userEvent.setup();
    render(<ApiKeySection userId="u1" />);
    vi.useFakeTimers({ toFake: ['Date'], now: new Date('2026-01-10T12:00:00Z') });

    await user.click(screen.getByRole('button', { name: /apiKeys\.createKey/ }));
    await user.type(screen.getByPlaceholderText(/apiKeys\.keyName/), 'svc');
    await user.click(screen.getByRole('combobox', { name: 'apiKeys.expiry' }));
    await user.click(await screen.findByRole('option', { name: 'apiKeys.expiryOptions.1y' }));
    await user.click(screen.getByRole('button', { name: 'common:create' }));

    expect(mockCreate).toHaveBeenCalledWith(
      expect.objectContaining({ userId: 'u1', name: 'svc', expiresAt: '2027-01-10T12:00:00.000Z' }),
    );
  });

  it('defaults to a key that never expires', async () => {
    const user = userEvent.setup();
    render(<ApiKeySection userId="u1" />);

    await user.click(screen.getByRole('button', { name: /apiKeys\.createKey/ }));
    await user.type(screen.getByPlaceholderText(/apiKeys\.keyName/), 'svc');
    await user.click(screen.getByRole('button', { name: 'common:create' }));

    expect(mockCreate).toHaveBeenCalledWith(expect.objectContaining({ expiresAt: null }));
  });

  it.each([
    ['active', makeKey()],
    ['revoked', makeKey({ is_active: false })],
    ['stopped', makeKey({ stopped_reason: 'account_changed' })],
  ] as const)('shows the %s state once as visible text', (status, key) => {
    listing([key]);
    render(<ApiKeySection userId="u1" />);

    const label = screen.getByText(`apiKeys.${status}`);
    expect(label).toBeVisible();
    expect(label).not.toHaveClass('sr-only');
  });

  it('shows the expiry date and marks an expired key', () => {
    listing([makeKey({ expires_at: '2020-01-01T00:00:00Z' })]);
    render(<ApiKeySection userId="u1" />);

    expect(screen.getByText('apiKeys.expired')).toBeVisible();
    expect(screen.getByText(/apiKeys\.expiredOn/)).toBeInTheDocument();
  });

  it('shows the server expiry even when the browser clock is a minute behind', () => {
    vi.useFakeTimers({ toFake: ['Date'], now: new Date('2026-01-10T12:00:00Z') });
    listing([makeKey({ expires_at: '2026-01-10T12:01:00Z', stopped_reason: 'expired' })]);
    render(<ApiKeySection userId="u1" />);

    expect(screen.getByTitle('apiKeys.expired')).toBeInTheDocument();
    expect(screen.queryByText('apiKeys.active')).not.toBeInTheDocument();
    expect(screen.getByText(/apiKeys\.expiredOn/)).toBeInTheDocument();
    expect(screen.queryByText(/apiKeys\.expiresOn/)).not.toBeInTheDocument();
  });

  it('gives an expired key the inactive status dot', () => {
    listing([makeKey({ expires_at: '2020-01-01T00:00:00Z' })]);
    const { container } = render(<ApiKeySection userId="u1" />);

    expect(container.querySelector('span.rounded-full.bg-destructive')).toBeInTheDocument();
    expect(container.querySelector('span.rounded-full.bg-success')).not.toBeInTheDocument();
  });

  it('titles the dot of an expired key as expired', () => {
    listing([makeKey({ expires_at: '2020-01-01T00:00:00Z' })]);
    const { container } = render(<ApiKeySection userId="u1" />);

    expect(container.querySelector('span.rounded-full')).toHaveAttribute('title', 'apiKeys.expired');
  });

  it('keeps a revoked key revoked but still dates its past expiry as expired', () => {
    listing([makeKey({ is_active: false, expires_at: '2020-01-01T00:00:00Z' })]);
    const { container } = render(<ApiKeySection userId="u1" />);

    expect(container.querySelector('span.rounded-full')).toHaveAttribute('title', 'apiKeys.revoked');
    expect(screen.queryByText('apiKeys.expired')).not.toBeInTheDocument();
    expect(screen.getByText(/apiKeys\.expiredOn/)).toBeInTheDocument();
    expect(screen.queryByText(/apiKeys\.expiresOn/)).not.toBeInTheDocument();
  });

  it('flips an open list to expired when a key passes its expiry', () => {
    vi.useFakeTimers({ toFake: ['Date', 'setTimeout', 'clearTimeout'] });
    vi.setSystemTime(new Date('2026-01-10T12:00:00Z'));
    listing([makeKey({ expires_at: '2026-01-10T12:01:00Z' })]);
    const { container } = render(<ApiKeySection userId="u1" />);
    expect(container.querySelector('span.rounded-full')).toHaveAttribute('title', 'apiKeys.active');

    act(() => {
      vi.advanceTimersByTime(61_000);
    });

    expect(container.querySelector('span.rounded-full')).toHaveAttribute('title', 'apiKeys.expired');
  });

  it('marks a key that an account change stopped and says why', () => {
    listing([makeKey({ stopped_reason: 'account_changed' })]);
    const { container } = render(<ApiKeySection userId="u1" />);

    expect(container.querySelector('span.rounded-full')).toHaveAttribute('title', 'apiKeys.stopped');
    expect(screen.queryByText('apiKeys.active')).not.toBeInTheDocument();
    expect(screen.getByText('apiKeys.stoppedReason.account_changed')).toBeVisible();
  });

  it('gives a revoked key no other reason', () => {
    listing([makeKey({ is_active: false, stopped_reason: 'revoked' })]);
    render(<ApiKeySection userId="u1" />);

    expect(screen.queryByText(/stoppedReason/)).not.toBeInTheDocument();
  });

  it('badges a key bound to one dataset', () => {
    listing([makeKey({ scope: 'dataset_write', dataset_id: 'ds-1' })]);
    render(<ApiKeySection userId="u1" />);
    expect(screen.getByText('admin:apiKeys.scopeDatasetWrite')).toBeInTheDocument();
  });

  it('badges an append-only key bound to one dataset', () => {
    listing([makeKey({ scope: 'dataset_append', dataset_id: 'ds-1' })]);
    render(<ApiKeySection userId="u1" />);
    expect(screen.getByText('admin:apiKeys.scopeDatasetAppend')).toBeInTheDocument();
  });

  it('still badges a scope this build does not know', () => {
    listing([makeKey({ scope: 'dataset_future', dataset_id: 'ds-1' })]);
    render(<ApiKeySection userId="u1" />);
    expect(screen.getByText('dataset_future')).toBeInTheDocument();
  });

  it('lets a key row wrap so it never widens the edit dialog', () => {
    listing([makeKey({ name: 'Webhook smoke', fingerprint: 'abcdefgh…wxyz', scope: 'dataset_write' })]);
    render(<ApiKeySection userId="u1" />);
    const name = screen.getByText('Webhook smoke');
    expect(name).toHaveClass('min-w-0', 'max-w-full', 'truncate');
    expect(name.parentElement).toHaveClass('flex-wrap');
  });
});

describe('ApiKeySection last use', () => {
  it('drops the "Last used" prefix from a key that was never used', () => {
    listing([makeKey()]);
    render(<ApiKeySection userId="u1" />);

    expect(screen.getByText(/apiKeys\.neverUsed/)).not.toHaveTextContent('apiKeys.lastUsed');
  });
});
