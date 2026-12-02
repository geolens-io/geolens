import { afterEach, describe, expect, it, vi } from 'vitest';

describe('fetchSamlMetadata', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.doUnmock('@/lib/constants');
    vi.resetModules();
  });

  it('requests the metadata under the configured API base', async () => {
    vi.resetModules();
    vi.doMock('@/lib/constants', () => ({ API_BASE: 'https://api.example.com/api' }));
    const fetchMock = vi.fn().mockResolvedValue(new Response('<xml/>', { status: 200 }));
    vi.stubGlobal('fetch', fetchMock);

    const { fetchSamlMetadata } = await import('../saml');
    await expect(fetchSamlMetadata('corp sso')).resolves.toBe('<xml/>');

    expect(fetchMock).toHaveBeenCalledWith(
      'https://api.example.com/api/auth/saml/corp%20sso/metadata',
    );
  });
});
