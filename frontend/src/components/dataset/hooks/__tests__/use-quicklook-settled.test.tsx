import { useQueryClient } from '@tanstack/react-query';
import { act, renderHook } from '@/test/test-utils';
import { getJobStatus } from '@/api/ingest';
import { useRefreshSearchWhenQuicklookLands } from '@/components/dataset/hooks/use-quicklook-settled';
import { ApiError } from '@/api/client';
import { queryKeys } from '@/lib/query-keys';
import { randomId } from '@/lib/random-id';
import { useAuthStore } from '@/stores/auth-store';

vi.mock('@/api/ingest', () => ({ getJobStatus: vi.fn() }));
vi.mock('@/components/import/hooks/use-ingest', async (importOriginal) => ({
  isDefinitiveJobError: (await importOriginal<typeof import('@/components/import/hooks/use-ingest')>()).isDefinitiveJobError,
}));

const mockGetJobStatus = vi.mocked(getJobStatus);
const TEST_TOKEN = randomId();

function status(quicklookPending: boolean) {
  return { id: 'job-1', status: 'complete', quicklook_pending: quicklookPending } as Awaited<
    ReturnType<typeof getJobStatus>
  >;
}

function renderWatch(jobId: string | null) {
  return renderHook(
    ({ jobId }) => {
      useRefreshSearchWhenQuicklookLands(jobId);
      return useQueryClient();
    },
    { initialProps: { jobId } },
  );
}

describe('useRefreshSearchWhenQuicklookLands', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    mockGetJobStatus.mockReset();
    useAuthStore.setState({ token: TEST_TOKEN });
  });
  afterEach(() => {
    vi.useRealTimers();
    useAuthStore.setState({ token: null });
  });

  it('waits for sign-in before polling a completed job', async () => {
    useAuthStore.setState({ token: null });
    mockGetJobStatus.mockResolvedValueOnce(status(false));
    const { result } = renderWatch('job-1');
    const invalidate = vi.spyOn(result.current, 'invalidateQueries');

    // test-wait: Advance past the first poll while signed out.
    await act(() => vi.advanceTimersByTimeAsync(2000));
    expect(mockGetJobStatus).not.toHaveBeenCalled();

    act(() => useAuthStore.setState({ token: TEST_TOKEN }));
    // test-wait: Allow the first poll after sign-in.
    await act(() => vi.advanceTimersByTimeAsync(2000));
    expect(mockGetJobStatus).toHaveBeenCalledExactlyOnceWith('job-1');
    expect(invalidate).toHaveBeenCalledWith({ queryKey: queryKeys.search.all });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: queryKeys.datasetSearch.all });
  });

  it('pauses an active watch on sign-out and resumes on sign-in', async () => {
    mockGetJobStatus.mockResolvedValue(status(true));
    renderWatch('job-1');

    // test-wait: Let the first pending status schedule another poll.
    await act(() => vi.advanceTimersByTimeAsync(2000));
    expect(mockGetJobStatus).toHaveBeenCalledTimes(1);

    act(() => useAuthStore.setState({ token: null }));
    // test-wait: Advance past the next scheduled poll after sign-out.
    await act(() => vi.advanceTimersByTimeAsync(2000));
    expect(mockGetJobStatus).toHaveBeenCalledTimes(1);

    act(() => useAuthStore.setState({ token: TEST_TOKEN }));
    // test-wait: Allow the next poll after sign-in.
    await act(() => vi.advanceTimersByTimeAsync(2000));
    expect(mockGetJobStatus).toHaveBeenNthCalledWith(2, 'job-1');
  });

  it('skips a settled job after signing back in but watches a new job', async () => {
    mockGetJobStatus.mockResolvedValue(status(false));
    const { result, rerender } = renderWatch('job-1');
    const invalidate = vi.spyOn(result.current, 'invalidateQueries');

    // test-wait: Let the first job settle and refresh both search caches.
    await act(() => vi.advanceTimersByTimeAsync(2000));
    expect(mockGetJobStatus).toHaveBeenCalledExactlyOnceWith('job-1');
    expect(invalidate).toHaveBeenCalledTimes(2);

    act(() => useAuthStore.setState({ token: null }));
    act(() => useAuthStore.setState({ token: TEST_TOKEN }));
    // test-wait: Advance past the first poll that sign-in could schedule.
    await act(() => vi.advanceTimersByTimeAsync(2000));
    expect(mockGetJobStatus).toHaveBeenCalledTimes(1);
    expect(invalidate).toHaveBeenCalledTimes(2);

    rerender({ jobId: 'job-2' });
    // test-wait: Let the new job settle.
    await act(() => vi.advanceTimersByTimeAsync(2000));
    expect(mockGetJobStatus).toHaveBeenNthCalledWith(2, 'job-2');
    expect(invalidate).toHaveBeenCalledTimes(4);
  });

  it('refreshes search results only once the quicklook is no longer pending', async () => {
    mockGetJobStatus
      .mockResolvedValueOnce(status(true))
      .mockResolvedValueOnce(status(false));
    const { result } = renderWatch('job-1');
    const invalidate = vi.spyOn(result.current, 'invalidateQueries');

    await act(() => vi.advanceTimersByTimeAsync(2000));
    expect(invalidate).not.toHaveBeenCalled();

    await act(() => vi.advanceTimersByTimeAsync(2000));
    expect(invalidate).toHaveBeenCalledWith({ queryKey: queryKeys.search.all });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: queryKeys.datasetSearch.all });
    expect(mockGetJobStatus).toHaveBeenCalledTimes(2);
  });

  it('does not poll without a job', async () => {
    renderWatch(null);

    await act(() => vi.advanceTimersByTimeAsync(10_000));

    expect(mockGetJobStatus).not.toHaveBeenCalled();
  });

  it('stops watching after a bounded number of polls', async () => {
    mockGetJobStatus.mockResolvedValue(status(true));
    renderWatch('job-1');

    await act(() => vi.advanceTimersByTimeAsync(10 * 60 * 1000));

    expect(mockGetJobStatus).toHaveBeenCalledTimes(30);
  });

  it('keeps polling through a transient read failure', async () => {
    mockGetJobStatus
      .mockRejectedValueOnce(new Error('network down'))
      .mockResolvedValueOnce(status(false));
    const { result } = renderWatch('job-1');
    const invalidate = vi.spyOn(result.current, 'invalidateQueries');

    await act(() => vi.advanceTimersByTimeAsync(4000));

    expect(invalidate).toHaveBeenCalledWith({ queryKey: queryKeys.search.all });
  });

  it('stops on a read that can never succeed', async () => {
    mockGetJobStatus.mockRejectedValue(new ApiError('gone', 404));
    renderWatch('job-1');

    await act(() => vi.advanceTimersByTimeAsync(60_000));

    expect(mockGetJobStatus).toHaveBeenCalledTimes(1);
  });
});
