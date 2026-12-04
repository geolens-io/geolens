/** getOAuthProviders rejects when the provider list can't be read, so the sign-in page can say so. */
import { getOAuthProviders } from '@/api/auth';

const fetchMock = vi.fn();

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal('fetch', fetchMock);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('getOAuthProviders', () => {
  it('returns the providers the server lists', async () => {
    const providers = [{ id: 'p1', display_name: 'Okta', provider_type: 'oidc' }];
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify(providers), { status: 200 }));

    await expect(getOAuthProviders()).resolves.toEqual(providers);
  });

  it('rejects when the server answers with an error', async () => {
    fetchMock.mockResolvedValueOnce(new Response('upstream down', { status: 503 }));

    await expect(getOAuthProviders()).rejects.toThrow();
  });

  it('rejects when the request fails', async () => {
    fetchMock.mockRejectedValueOnce(new TypeError('Failed to fetch'));

    await expect(getOAuthProviders()).rejects.toThrow();
  });
});
