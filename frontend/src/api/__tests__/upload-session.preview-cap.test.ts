/**
 * A batch previews at most two files at once, and a preview the server
 * refuses as busy is retried after its Retry-After instead of failing.
 */
import { ApiError, apiFetch } from '@/api/client';
import { previewFile } from '@/api/ingest';
import { clearUploadBatch, peekUploadBatch, removeUploadSessionEntry, startUploadEntry } from '@/api/upload-session';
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

function holdPreviews() {
  const pending = new Map<string, () => void>();
  mockApiFetch.mockImplementation((url) => {
    const jobId = String(url).split('/').pop() ?? '';
    return new Promise((resolve) => {
      pending.set(jobId, () => resolve(preview(jobId) as never));
    });
  });
  return pending;
}

function sentJobs() {
  return mockApiFetch.mock.calls.map(([url]) => String(url).split('/').pop());
}

function changeSession() {
  useAuthStore.setState({ sessionEpoch: useAuthStore.getState().sessionEpoch + 1 });
}

it('does not send a queued preview once another session has replaced the caller', async () => {
  const pending = holdPreviews();
  const first = previewFile('job-1');
  const second = previewFile('job-2');
  const queued = previewFile('job-3');
  await vi.waitFor(() => expect(pending.size).toBe(2));

  changeSession();
  pending.get('job-1')?.();

  await expect(queued).rejects.toMatchObject({ status: 401, unconfirmed: true });
  pending.get('job-2')?.();
  await Promise.all([first, second]);
  expect(sentJobs()).toEqual(['job-1', 'job-2']);
});

it('does not resend a busy preview once another session has replaced the caller', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout'] });
  mockApiFetch.mockRejectedValueOnce(busy(5_000));
  const refused = previewFile('job-1');
  const settled = expect(refused).rejects.toMatchObject({ status: 401, unconfirmed: true });
  await vi.waitFor(() => expect(mockApiFetch).toHaveBeenCalledTimes(1));

  changeSession();
  await vi.advanceTimersByTimeAsync(5_000);

  await settled;
  expect(mockApiFetch).toHaveBeenCalledTimes(1);
});

it('drops the queued preview of a removed file and sends the next one', async () => {
  const pending = holdPreviews();
  for (const name of ['a', 'b', 'c', 'd']) {
    startUploadEntry(name, new File(['{}'], `${name}.geojson`), false);
  }
  await vi.waitFor(() => expect(pending.size).toBe(2));
  await vi.waitFor(() => expect(statuses()).toEqual(['previewing', 'previewing', 'previewing', 'previewing']));

  removeUploadSessionEntry('c');
  pending.get('job-a.geojson')?.();
  await vi.waitFor(() => expect(pending.has('job-d.geojson')).toBe(true));
  pending.get('job-b.geojson')?.();
  pending.get('job-d.geojson')?.();

  await vi.waitFor(() => expect(statuses()).toEqual(['preview', 'preview', 'preview']));
  expect(sentJobs()).toEqual(['job-a.geojson', 'job-b.geojson', 'job-d.geojson']);
});

function busyOnceThenHold() {
  const pending = new Map<string, () => void>();
  const refused = new Set<string>();
  mockApiFetch.mockImplementation((url) => {
    const jobId = String(url).split('/').pop() ?? '';
    if (jobId === 'job-a.geojson' && !refused.has(jobId)) {
      refused.add(jobId);
      return Promise.reject(busy(5_000));
    }
    return new Promise((resolve) => {
      pending.set(jobId, () => resolve(preview(jobId) as never));
    });
  });
  return pending;
}

it('removing a file during its busy backoff frees its place at once and sends nothing more for it', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout'] });
  const pending = busyOnceThenHold();
  for (const name of ['a', 'b', 'c']) {
    startUploadEntry(name, new File(['{}'], `${name}.geojson`), false);
  }
  await vi.waitFor(() => expect(sentJobs()).toEqual(['job-a.geojson', 'job-b.geojson']));

  removeUploadSessionEntry('a');
  await vi.waitFor(() => expect(pending.has('job-c.geojson')).toBe(true), { interval: 0 });
  await vi.advanceTimersByTimeAsync(60_000);
  pending.get('job-b.geojson')?.();
  pending.get('job-c.geojson')?.();

  await vi.waitFor(() => expect(statuses()).toEqual(['preview', 'preview']));
  expect(sentJobs()).toEqual(['job-a.geojson', 'job-b.geojson', 'job-c.geojson']);
});

it('removing a file as its backoff ends sends nothing more for it', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout'] });
  const pending = busyOnceThenHold();
  startUploadEntry('a', new File(['{}'], 'a.geojson'), false);
  await vi.waitFor(() => expect(mockApiFetch).toHaveBeenCalledTimes(1));

  vi.advanceTimersByTime(5_000);
  removeUploadSessionEntry('a');
  await vi.advanceTimersByTimeAsync(60_000);

  expect(sentJobs()).toEqual(['job-a.geojson']);
  expect(pending.size).toBe(0);
});

it('a session change ends the old session\'s busy backoffs and frees their places at once', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout'] });
  const pending = new Map<string, () => void>();
  mockApiFetch.mockImplementation((url) => {
    const jobId = String(url).split('/').pop() ?? '';
    if (jobId === 'job-old-1' || jobId === 'job-old-2') return Promise.reject(busy(30_000));
    return new Promise((resolve) => {
      pending.set(jobId, () => resolve(preview(jobId) as never));
    });
  });
  const old = ['job-old-1', 'job-old-2'].map((jobId) => {
    const refused = previewFile(jobId);
    return expect(refused).rejects.toMatchObject({ status: 401, unconfirmed: true });
  });
  await vi.waitFor(() => expect(sentJobs()).toEqual(['job-old-1', 'job-old-2']), { interval: 0 });

  changeSession();
  const fresh = previewFile('job-new');
  await vi.waitFor(() => expect(pending.has('job-new')).toBe(true), { interval: 0 });
  await Promise.all(old);
  pending.get('job-new')?.();
  await fresh;

  expect(sentJobs()).toEqual(['job-old-1', 'job-old-2', 'job-new']);
});
