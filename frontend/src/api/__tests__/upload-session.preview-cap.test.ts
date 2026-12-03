/**
 * A batch previews at most two files at once, and a preview the server
 * refuses as busy is retried after its Retry-After instead of failing.
 */
import { ApiError, apiFetch } from '@/api/client';
import { clearUploadBatch, peekUploadBatch, startUploadEntry } from '@/api/upload-session';
import { useAuthStore } from '@/stores/auth-store';

const mockUploadFile = vi.fn();

vi.mock('@/api/client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/client')>()),
  apiFetch: vi.fn(),
}));

vi.mock('@/api/ingest', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/ingest')>()),
  uploadFile: (...args: unknown[]) => mockUploadFile(...args),
}));

vi.mock('@/lib/report', () => ({
  reportNetworkError: vi.fn(),
}));

const mockApiFetch = vi.mocked(apiFetch);
const initialAuthState = useAuthStore.getState();

function preview(jobId: string) {
  return { job_id: jobId, layer_name: 'a', layers: [], geometry_type: 'Point' };
}

function busy(retryAfterMs: number): ApiError {
  const error = new ApiError('busy', 429);
  error.retryAfterMs = retryAfterMs;
  return error;
}

function statuses() {
  return peekUploadBatch()?.entries.map((entry) => entry.status) ?? [];
}

beforeEach(() => {
  vi.clearAllMocks();
  clearUploadBatch();
  useAuthStore.setState({ ...initialAuthState, user: null });
  mockUploadFile.mockImplementation(async (file: File) => ({ job_id: `job-${file.name}`, status: 'pending' }));
});

afterEach(() => {
  vi.useRealTimers();
  clearUploadBatch();
});

it('previews a batch of five files at most two at a time', async () => {
  let inFlight = 0;
  let mostInFlight = 0;
  const pending: Array<() => void> = [];
  mockApiFetch.mockImplementation((url) => {
    inFlight += 1;
    mostInFlight = Math.max(mostInFlight, inFlight);
    const jobId = String(url).split('/').pop() ?? '';
    return new Promise((resolve) => {
      pending.push(() => {
        inFlight -= 1;
        resolve(preview(jobId) as never);
      });
    });
  });

  for (const name of ['a', 'b', 'c', 'd', 'e']) {
    startUploadEntry(name, new File(['{}'], `${name}.geojson`), false);
  }

  let settled = 0;
  while (settled < 5) {
    await vi.waitFor(() => expect(pending.length).toBeGreaterThan(0));
    pending.shift()?.();
    settled += 1;
  }

  await vi.waitFor(() => expect(statuses()).toEqual(['preview', 'preview', 'preview', 'preview', 'preview']));
  expect(mostInFlight).toBe(2);
  expect(mockApiFetch).toHaveBeenCalledTimes(5);
});

it('retries a preview refused as busy and ends ready, without uploading again', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout'] });
  mockApiFetch
    .mockRejectedValueOnce(busy(5_000))
    .mockResolvedValueOnce(preview('job-a.geojson') as never);

  startUploadEntry('a', new File(['{}'], 'a.geojson'), false);

  await vi.waitFor(() => expect(mockApiFetch).toHaveBeenCalledTimes(1));
  expect(statuses()).toEqual(['previewing']);
  await vi.advanceTimersByTimeAsync(5_000);

  await vi.waitFor(() => expect(statuses()).toEqual(['preview']));
  expect(mockApiFetch).toHaveBeenCalledTimes(2);
  expect(mockUploadFile).toHaveBeenCalledTimes(1);
});

it('gives up after a bounded number of busy answers', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout'] });
  mockApiFetch.mockRejectedValue(busy(1_000));

  startUploadEntry('a', new File(['{}'], 'a.geojson'), false);

  for (let i = 0; i < 40 && statuses()[0] !== 'upload-failed'; i += 1) {
    await vi.advanceTimersByTimeAsync(30_000);
  }
  expect(statuses()).toEqual(['upload-failed']);
  expect(mockApiFetch.mock.calls.length).toBeGreaterThan(1);
  expect(mockApiFetch.mock.calls.length).toBeLessThan(20);
  expect(mockUploadFile).toHaveBeenCalledTimes(1);
});
