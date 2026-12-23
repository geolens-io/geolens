/** Each rotation is one POST without a body, to the slashed path the API declares. */
import { apiFetch } from '@/api/client';
import { rotateEmbedToken } from '@/api/embed-tokens';
import { rotateShareToken } from '@/api/maps';

vi.mock('@/api/client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/client')>()),
  apiFetch: vi.fn(),
}));

const mockApiFetch = vi.mocked(apiFetch);

beforeEach(() => mockApiFetch.mockReset());

it('rotateEmbedToken posts to the token', async () => {
  await rotateEmbedToken('m1', 't1');

  expect(mockApiFetch.mock.calls).toEqual([['/maps/m1/embed-tokens/t1/rotate/', { method: 'POST' }]]);
});

it("rotateShareToken posts to the map's share link", async () => {
  await rotateShareToken('m1');

  expect(mockApiFetch.mock.calls).toEqual([['/maps/m1/share/rotate/', { method: 'POST' }]]);
});
