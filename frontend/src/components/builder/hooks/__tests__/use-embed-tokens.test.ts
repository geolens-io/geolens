import { renderHook, waitFor } from '@/test/test-utils';
import { vi } from 'vitest';

vi.mock('@/api/embed-tokens', () => ({
  createEmbedToken: vi.fn(),
  listEmbedTokens: vi.fn(),
  updateEmbedTokenOrigins: vi.fn(),
  rotateEmbedToken: vi.fn(),
}));

import { createEmbedToken, listEmbedTokens, rotateEmbedToken } from '@/api/embed-tokens';
import { useCreateEmbedToken, useMapEmbedTokens, useRotateEmbedToken } from '@/components/builder/hooks/use-embed-tokens';

const mockCreateEmbedToken = vi.mocked(createEmbedToken);
const mockListEmbedTokens = vi.mocked(listEmbedTokens);
const mockRotateEmbedToken = vi.mocked(rotateEmbedToken);

describe('useMapEmbedTokens', () => {
  beforeEach(() => vi.clearAllMocks());

  it('fetches embed tokens for a map', async () => {
    const data = { tokens: [{ id: 't1', token: 'abc' }], total: 1 };
    mockListEmbedTokens.mockResolvedValueOnce(data as never);

    const { result } = renderHook(() => useMapEmbedTokens('m1'));

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual(data);
    expect(mockListEmbedTokens).toHaveBeenCalledWith('m1');
  });

  it('does not fetch when mapId is undefined', () => {
    const { result } = renderHook(() => useMapEmbedTokens(undefined));

    expect(result.current.fetchStatus).toBe('idle');
    expect(mockListEmbedTokens).not.toHaveBeenCalled();
  });

  it('returns error state on failure', async () => {
    mockListEmbedTokens.mockRejectedValueOnce(new Error('Forbidden'));

    const { result } = renderHook(() => useMapEmbedTokens('m1'));

    await waitFor(() => expect(result.current.isError).toBe(true));
  });
});

describe('useCreateEmbedToken', () => {
  beforeEach(() => vi.clearAllMocks());

  it('calls createEmbedToken on mutate', async () => {
    const created = { id: 't2', token: 'xyz', expires_at: '2026-05-01' };
    mockCreateEmbedToken.mockResolvedValueOnce(created as never);

    const { result } = renderHook(() => useCreateEmbedToken());

    await result.current.mutateAsync({ mapId: 'm1', expiresInDays: 30 });

    expect(mockCreateEmbedToken).toHaveBeenCalledWith('m1', 30, undefined);
  });
});

describe('useRotateEmbedToken', () => {
  beforeEach(() => vi.clearAllMocks());

  it('calls rotateEmbedToken on mutate', async () => {
    const rotated = { id: 't2', raw_token: 'et_new' };
    mockRotateEmbedToken.mockResolvedValueOnce(rotated as never);

    const { result } = renderHook(() => useRotateEmbedToken());

    await expect(result.current.mutateAsync({ mapId: 'm1', tokenId: 't1' })).resolves.toEqual(rotated);
    expect(mockRotateEmbedToken).toHaveBeenCalledWith('m1', 't1');
  });

  it('reads the token list again after a failure, whose token may be gone', async () => {
    mockListEmbedTokens.mockResolvedValue({ tokens: [], total: 0 });
    mockRotateEmbedToken.mockRejectedValueOnce(new Error('Not found'));

    const { result } = renderHook(() => ({ list: useMapEmbedTokens('m1'), rotate: useRotateEmbedToken() }));
    await waitFor(() => expect(result.current.list.isSuccess).toBe(true));

    await expect(result.current.rotate.mutateAsync({ mapId: 'm1', tokenId: 'gone' })).rejects.toThrow('Not found');
    await waitFor(() => expect(mockListEmbedTokens).toHaveBeenCalledTimes(2));
  });
});
