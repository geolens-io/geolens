/** getTileTokensBatch asks for at most 50 datasets per request and merges the answers. */
import { apiFetch } from '@/api/client';
import { getTileTokensBatch } from '@/api/tiles';

vi.mock('@/api/client', () => ({ apiFetch: vi.fn() }));

const mockApiFetch = vi.mocked(apiFetch);

function sentIds(call: number): string[] {
  const init = mockApiFetch.mock.calls[call][1] as RequestInit;
  return JSON.parse(init.body as string).dataset_ids;
}

beforeEach(() => {
  mockApiFetch.mockReset();
  mockApiFetch.mockImplementation(async (_path, init) => {
    const ids: string[] = JSON.parse((init as RequestInit).body as string).dataset_ids;
    if (ids.length > 50) throw new Error('422: at most 50 dataset ids');
    return { tokens: Object.fromEntries(ids.map((id) => [id, { error: 'not_found' }])) };
  });
});

describe('getTileTokensBatch', () => {
  it('returns a token for every one of 120 datasets', async () => {
    const ids = Array.from({ length: 120 }, (_, i) => `ds-${i}`);

    const { tokens } = await getTileTokensBatch(ids, 'embed-raw');

    expect(Object.keys(tokens).sort()).toEqual([...ids].sort());
    expect(mockApiFetch).toHaveBeenCalledTimes(3);
    expect([sentIds(0).length, sentIds(1).length, sentIds(2).length]).toEqual([50, 50, 20]);
    for (const call of mockApiFetch.mock.calls) {
      expect(call[0]).toBe('/tiles/tokens/');
      expect((call[1] as RequestInit).headers).toEqual({ 'X-Embed-Token': 'embed-raw' });
    }
  });

  it('sends 50 or fewer datasets in one request', async () => {
    const ids = Array.from({ length: 50 }, (_, i) => `ds-${i}`);

    await getTileTokensBatch(ids);

    expect(mockApiFetch).toHaveBeenCalledTimes(1);
    expect(sentIds(0)).toEqual(ids);
  });
});
