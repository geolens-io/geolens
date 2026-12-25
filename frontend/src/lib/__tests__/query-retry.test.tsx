import { QueryClientProvider } from '@tanstack/react-query';
import { renderHook, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { ApiError } from '@/api/client';
import { useDataset, useDatasetRows } from '@/components/dataset/hooks/use-dataset';
import { useDatasetJobStatus } from '@/components/import/hooks/use-ingest';
import { useMap } from '@/hooks/use-maps';
import { useEnterpriseOnlyTabs } from '@/hooks/use-settings';
import { useStory, useStoryDraft } from '@/hooks/use-stories';
import { createAppQueryClient } from '@/start-app';
import { useAuthStore } from '@/stores/auth-store';

vi.mock('@/index.css', () => ({}));

const HOOKS: [string, () => { error: Error | null; isError: boolean }][] = [
  ['the default', () => useDatasetRows('d1', 50, 0)],
  ['a dataset', () => useDataset('d1')],
  ['a map', () => useMap('m1')],
  ['a story', () => useStory('s1')],
  ['a story draft', () => useStoryDraft('s1')],
  ['an ingest job', () => useDatasetJobStatus('d1')],
  ['the enterprise tabs', () => useEnterpriseOnlyTabs()],
];

describe('automatic query retries', () => {
  const initial = useAuthStore.getState();
  const fetchMock = vi.fn();

  beforeEach(() => {
    fetchMock.mockReset();
    vi.stubGlobal('fetch', fetchMock);
    useAuthStore.setState({ token: 'token', refreshToken: null, expiresAt: null });
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    useAuthStore.setState(initial, true);
  });

  function answer(status: number, body: object) {
    fetchMock.mockImplementation(async () => new Response(JSON.stringify(body), { status }));
  }

  async function settle(hook: (typeof HOOKS)[number][1]) {
    const client = createAppQueryClient();
    client.setDefaultOptions({
      queries: { ...client.getDefaultOptions().queries, retryDelay: 0 },
    });
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    const { result } = renderHook(hook, { wrapper });
    await waitFor(() => expect(result.current.isError).toBe(true));
    return result.current.error;
  }

  it.each(HOOKS)('sends %s once when its query timed out', async (_label, hook) => {
    answer(503, {
      title: 'Query timed out',
      status: 503,
      detail: 'Server prose',
      code: 'query_timeout',
    });

    const error = await settle(hook);

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(error).toBeInstanceOf(ApiError);
    expect(error?.message).toBe(
      'The query took too long. Ask for less data, or ask an administrator to raise the limit.',
    );
  });

  it.each(HOOKS)('still resends %s after another 503', async (_label, hook) => {
    answer(503, { title: 'Database unavailable', status: 503, detail: 'Please retry.' });

    await settle(hook);

    expect(fetchMock.mock.calls.length).toBeGreaterThan(1);
  });

  it.each([
    ['a dataset', () => useDataset('d1'), 404],
    ['a map', () => useMap('m1'), 403],
    ['a story draft', () => useStoryDraft('s1'), 403],
  ] as const)('sends %s once when the answer is final', async (_label, hook, status) => {
    answer(status, { detail: 'No' });

    await settle(hook);

    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});
