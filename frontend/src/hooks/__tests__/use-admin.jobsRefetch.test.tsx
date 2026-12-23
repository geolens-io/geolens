// useAdminJobs needs a refetchInterval, otherwise a retried job keeps
// showing its pre-retry status until the page is reloaded.
import { renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createElement } from 'react';
import { useAdminJobs, useJobsRefreshWhile } from '@/hooks/use-admin';
import { queryKeys } from '@/lib/query-keys';
import type { AdminJobListResponse } from '@/types/api';

const mockListAdminJobs = vi.fn();
vi.mock('@/api/admin', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/admin')>();
  return { ...actual, listAdminJobs: (...args: unknown[]) => mockListAdminJobs(...args) };
});

function makeJob(status: 'pending' | 'running' | 'complete' | 'failed'): AdminJobListResponse['jobs'][number] {
  return {
    id: 'job-1',
    status,
    source_filename: 'a.gpkg',
    dataset_id: null,
    error_message: null,
    can_retry: status === 'failed',
    retry_reason: null,
    user_metadata: null,
    created_by: null,
    username: null,
    started_at: null,
    completed_at: null,
    created_at: '2026-09-09T00:00:00Z',
  };
}

function createWrapper() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return ({ children }: { children: React.ReactNode }) =>
    createElement(QueryClientProvider, { client: queryClient }, children);
}

describe('useAdminJobs polling (#2033)', () => {
  beforeEach(() => {
    mockListAdminJobs.mockReset();
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('keeps polling a non-terminal row and picks up its settled status without a manual refetch', async () => {
    mockListAdminJobs
      .mockResolvedValueOnce({ jobs: [makeJob('running')], total: 1 })
      .mockResolvedValueOnce({ jobs: [makeJob('complete')], total: 1 });

    const { result } = renderHook(() => useAdminJobs({}), { wrapper: createWrapper() });

    await waitFor(() => expect(result.current.data?.jobs[0].status).toBe('running'));
    expect(mockListAdminJobs).toHaveBeenCalledTimes(1);

    await vi.advanceTimersByTimeAsync(3_000);

    await waitFor(() => expect(result.current.data?.jobs[0].status).toBe('complete'));
    expect(mockListAdminJobs).toHaveBeenCalledTimes(2);
  });

  it('stops polling once every row is terminal', async () => {
    mockListAdminJobs.mockResolvedValue({ jobs: [makeJob('complete')], total: 1 });

    const { result } = renderHook(() => useAdminJobs({}), { wrapper: createWrapper() });

    await waitFor(() => expect(result.current.data?.jobs[0].status).toBe('complete'));
    expect(mockListAdminJobs).toHaveBeenCalledTimes(1);

    await vi.advanceTimersByTimeAsync(10_000);

    // No further fetches — nothing left to watch.
    expect(mockListAdminJobs).toHaveBeenCalledTimes(1);
  });

  it('keeps rechecking a row held for review until it is accepted', async () => {
    const held = { ...makeJob('failed'), review_state: 'awaiting' as const };
    mockListAdminJobs
      .mockResolvedValueOnce({ jobs: [held], total: 1 })
      .mockResolvedValueOnce({ jobs: [{ ...held, review_state: 'resolved' }], total: 1 });

    const { result } = renderHook(() => useAdminJobs({}), { wrapper: createWrapper() });

    await waitFor(() => expect(result.current.data?.jobs[0].review_state).toBe('awaiting'));
    await vi.advanceTimersByTimeAsync(15_000);

    await waitFor(() => expect(result.current.data?.jobs[0].review_state).toBe('resolved'));
    expect(mockListAdminJobs).toHaveBeenCalledTimes(2);
  });
});

describe('useJobsRefreshWhile', () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('refetches the jobs every 15 seconds only while active', async () => {
    const queryClient = new QueryClient();
    const invalidate = vi.spyOn(queryClient, 'invalidateQueries');
    const wrapper = ({ children }: { children: React.ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { rerender } = renderHook(({ active }) => useJobsRefreshWhile(active), {
      wrapper,
      initialProps: { active: true },
    });

    // test-wait: two refresh periods on fake timers.
    await vi.advanceTimersByTimeAsync(30_000);
    expect(invalidate).toHaveBeenCalledTimes(2);
    expect(invalidate).toHaveBeenCalledWith({ queryKey: queryKeys.admin.allJobs });

    rerender({ active: false });
    // test-wait: two more periods, with nothing left to refresh.
    await vi.advanceTimersByTimeAsync(30_000);
    expect(invalidate).toHaveBeenCalledTimes(2);
  });

  it('stops refreshing ten minutes after it started', async () => {
    const queryClient = new QueryClient();
    const invalidate = vi.spyOn(queryClient, 'invalidateQueries');
    const wrapper = ({ children }: { children: React.ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    renderHook(() => useJobsRefreshWhile(true), { wrapper });

    // test-wait: the whole ten-minute window on fake timers.
    await vi.advanceTimersByTimeAsync(10 * 60_000);
    expect(invalidate).toHaveBeenCalledTimes(40);
    // test-wait: five minutes past the window.
    await vi.advanceTimersByTimeAsync(5 * 60_000);
    expect(invalidate).toHaveBeenCalledTimes(40);
  });
});
