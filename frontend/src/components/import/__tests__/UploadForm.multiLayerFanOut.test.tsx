/**
 * UploadForm multi-layer fan-out (single commitFanOut call).
 *
 * Tests:
 * (a) single-layer entry: commitFanOut NOT called
 * (b) multi-layer entry: commitFanOut called ONCE with all layers in payload
 * (c) results modal renders per-layer success/failure from FanOutCommitResponse
 * (d) entry transitions to 'tracking' on full success; commit-failed on any failure
 * (e) network-level failure (commitFanOut throws) → all layers shown as failed
 *
 * 03 resolved: commitImport is NOT called at all — single commitFanOut
 * replaces the N-commit loop that the backend rejected after job_id #1.
 */
import { render, screen, act, waitFor } from '@/test/test-utils';
import { UploadForm } from '../UploadForm';
import { clearUploadBatch } from '@/api/upload-session';

// ---------------------------------------------------------------------------
// Module mocks
// ---------------------------------------------------------------------------

vi.mock('@/api/ingest', () => ({
  uploadFile: vi.fn(),
  uploadPresigned: vi.fn(),
  previewFile: vi.fn(),
  commitImport: vi.fn(),
}));

// Mock commitFanOut from datasets.ts (single-call fan-out)
vi.mock('@/api/datasets', () => ({
  commitFanOut: vi.fn(),
}));

vi.mock('@/components/import/hooks/use-ingest', () => ({
  useUploadConfig: () => ({ data: null }),
}));

// Stub heavy child components
vi.mock('../FileDropzone', () => ({
  FileDropzone: ({ onFilesAccepted }: { onFilesAccepted: (files: File[]) => void }) => (
    <div data-testid="file-dropzone">
      <button
        data-testid="simulate-drop"
        onClick={() =>
          onFilesAccepted([new File(['{}'], 'test.gpkg', { type: 'application/octet-stream' })])
        }
      >
        Drop
      </button>
    </div>
  ),
}));

vi.mock('../BulkUploadProgress', () => ({
  BulkUploadProgress: () => <div data-testid="bulk-upload-progress" />,
}));

vi.mock('../BulkReviewList', () => ({
  BulkReviewList: ({
    onCommitSingle,
    onCommitAll,
    onRemove,
    onIngestAllLayers,
    entries,
  }: {
    onCommitSingle: (id: string, req: object) => void;
    onCommitAll: () => void;
    onRemove: (id: string) => void;
    onIngestAllLayers?: (id: string) => void;
    entries: Array<{ id: string; fileName: string }>;
  }) => (
    <div data-testid="bulk-review-list">
      {entries.map((e) => (
        <div key={e.id} data-testid={`entry-${e.id}`}>
          <button data-testid={`commit-${e.id}`} onClick={() => onCommitSingle(e.id, { title: e.fileName })}>
            Commit
          </button>
          <button data-testid={`ingest-all-${e.id}`} onClick={() => onIngestAllLayers?.(e.id)}>
            Ingest all
          </button>
          <button data-testid={`remove-${e.id}`} onClick={() => onRemove(e.id)}>
            Remove
          </button>
        </div>
      ))}
      <button data-testid="commit-all" onClick={onCommitAll}>
        Commit All
      </button>
    </div>
  ),
}));

vi.mock('../BulkTrackingList', () => ({
  BulkTrackingList: ({
    entries,
  }: {
    entries: Array<{ id: string; jobId: string | null; submittedKind?: string | null }>;
  }) => (
    <div data-testid="bulk-tracking-list">
      {entries.map((e) => (
        <div key={e.id} data-testid={`tracked-${e.jobId}`} data-kind={e.submittedKind} />
      ))}
    </div>
  ),
}));

vi.mock('sonner', () => ({
  toast: { success: vi.fn(), warning: vi.fn() },
}));

// ---------------------------------------------------------------------------
// Imports and helpers
// ---------------------------------------------------------------------------

import { commitImport, previewFile, uploadFile } from '@/api/ingest';
import { commitFanOut } from '@/api/datasets';
import { toast } from 'sonner';

const mockUploadFile = vi.mocked(uploadFile);
const mockPreviewFile = vi.mocked(previewFile);
const mockCommitImport = vi.mocked(commitImport);
const mockCommitFanOut = vi.mocked(commitFanOut);
const mockToast = vi.mocked(toast.success);

/** Multi-layer file preview fixture (layerCount layers). */
function makeMultiLayerPreview(layerCount: number = 2) {
  return {
    job_id: 'job-1',
    source_filename: 'test.gpkg',
    columns: [],
    row_count: 0,
    geometry_type: 'Point' as string | null,
    crs: null,
    latlon_candidates: null,
    layer_name: 'layer_a',
    layers: Array.from({ length: layerCount }, (_, i) => ({
      name: `layer_${String.fromCharCode(97 + i)}`,
      feature_count: 10 * (i + 1),
      field_count: 3,
    })),
    sample_rows: [],
    feature_count: 10,
    detected_geometry_columns: null,
  };
}

/** Single-layer file preview fixture. */
function makeSingleLayerPreview() {
  return {
    job_id: 'job-1',
    source_filename: 'test.gpkg',
    columns: [],
    row_count: 0,
    geometry_type: 'Point',
    crs: null,
    latlon_candidates: null,
    layer_name: 'only',
    layers: [{ name: 'only', feature_count: 5, field_count: 2 }],
    sample_rows: [],
    feature_count: 5,
    detected_geometry_columns: null,
  };
}

/** Build a FanOutCommitResponse fixture from a list of layer outcomes. */
function makeFanOutResponse(
  layerResults: Array<{ layer_name: string; status: 'queued' | 'failed'; error?: string }>,
) {
  return {
    fan_out_id: 'job-1',
    results: layerResults.map((r) => ({
      layer_name: r.layer_name,
      new_job_id: r.status === 'queued' ? `new-${r.layer_name}` : null,
      dataset_id: null,
      status: r.status,
      error: r.error ?? null,
    })),
  };
}

/** Drive UploadForm to the reviewing phase with the given preview. */
async function driveToReview(preview: ReturnType<typeof makeMultiLayerPreview>) {
  mockUploadFile.mockResolvedValue({ job_id: 'job-1' } as never);
  mockPreviewFile.mockResolvedValue(preview as never);

  render(<UploadForm />);

  await act(async () => {
    screen.getByTestId('simulate-drop').click();
  });

  await screen.findByTestId('bulk-review-list');
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

describe('UploadForm — multi-layer fan-out via commitFanOut (GPKG-03 Phase 1058-04)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    // UploadForm drives uploads through the module-scoped
    // upload-session singleton. Test (a) deliberately leaves its entry
    // in the session (single-layer fan-out is a no-op), which would
    // otherwise be ADOPTED by the next test's render() in place of its own
    // fresh drop.
    clearUploadBatch();
  });

  it('(a) does nothing for single-layer entries — commitFanOut NOT called', async () => {
    await driveToReview(makeSingleLayerPreview());

    const entries = screen.getAllByTestId(/^entry-/);
    const entryId = entries[0].getAttribute('data-testid')!.replace('entry-', '');

    await act(async () => {
      screen.getByTestId(`ingest-all-${entryId}`).click();
    });

    expect(mockCommitFanOut).not.toHaveBeenCalled();
    expect(mockCommitImport).not.toHaveBeenCalled();
  });

  it('(b) commitFanOut called ONCE with all layers — NOT N separate commitImport calls', async () => {
    mockCommitFanOut.mockResolvedValue(
      makeFanOutResponse([
        { layer_name: 'layer_a', status: 'queued' },
        { layer_name: 'layer_b', status: 'queued' },
        { layer_name: 'layer_c', status: 'queued' },
      ]) as never,
    );

    await driveToReview(makeMultiLayerPreview(3));

    const entries = screen.getAllByTestId(/^entry-/);
    const entryId = entries[0].getAttribute('data-testid')!.replace('entry-', '');

    await act(async () => {
      screen.getByTestId(`ingest-all-${entryId}`).click();
    });

    await waitFor(() => {
      expect(mockCommitFanOut).toHaveBeenCalledTimes(1);
    });

    // commitImport must NOT be called
    expect(mockCommitImport).not.toHaveBeenCalled();

    // Verify payload: jobId + all 3 layers
    const [jobId, layersArg] = mockCommitFanOut.mock.calls[0];
    expect(jobId).toBe('job-1');
    expect(layersArg).toHaveLength(3);

    const layerNames = layersArg.map((l: { layer_name: string }) => l.layer_name);
    expect(layerNames).toContain('layer_a');
    expect(layerNames).toContain('layer_b');
    expect(layerNames).toContain('layer_c');

    // Each layer should have a derived title
    const titles = layersArg.map((l: { title?: string }) => l.title);
    expect(titles[0]).toMatch(/^test: layer_/);
  });

  it('(c) results modal renders per-layer success/failure from FanOutCommitResponse', async () => {
    mockCommitFanOut.mockResolvedValue(
      makeFanOutResponse([
        { layer_name: 'layer_a', status: 'queued' },
        { layer_name: 'layer_b', status: 'failed', error: 'Dispatch failed' },
      ]) as never,
    );

    await driveToReview(makeMultiLayerPreview(2));

    const entries = screen.getAllByTestId(/^entry-/);
    const entryId = entries[0].getAttribute('data-testid')!.replace('entry-', '');

    await act(async () => {
      screen.getByTestId(`ingest-all-${entryId}`).click();
    });

    await waitFor(() => {
      expect(screen.getByText('Multi-layer ingest results')).toBeInTheDocument();
    });

    // Summary shows 1 succeeded + 1 failed
    expect(screen.getByText('1 succeeded, 1 failed.')).toBeInTheDocument();

    // Both layer names appear in the modal
    expect(screen.getByText('layer_a')).toBeInTheDocument();
    expect(screen.getByText('layer_b')).toBeInTheDocument();

    // Error message for the failed layer
    expect(screen.getByText('Dispatch failed')).toBeInTheDocument();

    // The layer that DID queue (layer_a) must still get
    // its own tracked entry — closing the modal (the parent stays visible
    // with the partial-failure error until then) reveals it.
    await act(async () => {
      screen.getByText('Close', { selector: 'button' }).click();
    });
    await waitFor(() => {
      expect(screen.getByTestId('bulk-tracking-list')).toBeInTheDocument();
    });
    expect(screen.getByTestId('tracked-new-layer_a')).toHaveAttribute('data-kind', 'vector');
  });

  it('explains queue failures and only tracks the layer that was queued', async () => {
    mockCommitFanOut.mockResolvedValue(makeFanOutResponse([
      { layer_name: 'layer_a', status: 'queued' },
      { layer_name: 'layer_b', status: 'failed', error: 'queue_unavailable' },
      { layer_name: 'layer_c', status: 'failed', error: 'dispatch_failed' },
    ]));
    await driveToReview(makeMultiLayerPreview(3));

    await act(async () => screen.getByText('Ingest all').click());
    expect(screen.getByText('1 succeeded, 2 failed.')).toBeInTheDocument();
    expect(screen.getByText('The import queue is unavailable.')).toBeInTheDocument();
    expect(screen.getByText('Could not queue this layer for import.')).toBeInTheDocument();
    expect(screen.queryByText(/queue_unavailable|dispatch_failed|retry by/i)).not.toBeInTheDocument();
    expect(mockToast).not.toHaveBeenCalled();

    await act(async () => screen.getByText('Close', { selector: 'button' }).click());
    expect(screen.getByTestId('tracked-new-layer_a')).toBeInTheDocument();
    expect(screen.queryByTestId('tracked-new-layer_b')).not.toBeInTheDocument();
    expect(screen.queryByTestId('tracked-new-layer_c')).not.toBeInTheDocument();
  });

  it.each(['queued', 'failed'] as const)('tracks an unconfirmed layer with a %s sibling', async (status) => {
    mockCommitFanOut.mockResolvedValue(makeFanOutResponse([
      { layer_name: 'layer_a', status: 'queued', error: 'dispatch_unconfirmed' },
      { layer_name: 'layer_b', status, error: status === 'failed' ? 'dispatch_failed' : undefined },
    ]));
    await driveToReview(makeMultiLayerPreview());

    await act(async () => screen.getByText('Ingest all').click());
    expect(mockToast).not.toHaveBeenCalled();
    expect(screen.getByText('Awaiting confirmation')).toBeInTheDocument();
    expect(screen.getByText(status === 'queued'
      ? '1 queued, 1 awaiting confirmation, 0 failed.'
      : '0 queued, 1 awaiting confirmation, 1 failed.')).toBeInTheDocument();
    expect(screen.queryByText(/dispatch_unconfirmed|dispatch_failed|retry by/i)).not.toBeInTheDocument();

    await act(async () => screen.getByText('Close', { selector: 'button' }).click());
    expect(screen.getByTestId('tracked-new-layer_a')).toHaveAttribute('data-kind', 'vector');
    expect(screen.queryAllByTestId('tracked-new-layer_b')).toHaveLength(status === 'queued' ? 1 : 0);
    if (status === 'queued') expect(screen.queryByTestId('tracked-job-1')).not.toBeInTheDocument();
    expect(mockCommitFanOut).toHaveBeenCalledTimes(1);
    expect(mockCommitImport).not.toHaveBeenCalled();
  });

  it('(d) entry transitions to tracking on full success; toast fires', async () => {
    mockCommitFanOut.mockResolvedValue(
      makeFanOutResponse([
        { layer_name: 'layer_a', status: 'queued' },
        { layer_name: 'layer_b', status: 'queued' },
      ]) as never,
    );

    await driveToReview(makeMultiLayerPreview(2));

    const entries = screen.getAllByTestId(/^entry-/);
    const entryId = entries[0].getAttribute('data-testid')!.replace('entry-', '');

    await act(async () => {
      screen.getByTestId(`ingest-all-${entryId}`).click();
    });

    // On full success, toast fires and entry moves to 'tracking'
    await waitFor(() => {
      expect(mockToast).toHaveBeenCalledWith(expect.stringContaining('Import of 2 layers started'));
    });

    // Phase transitions to tracking (all entries tracking → tracking phase)
    await waitFor(() => {
      expect(screen.getByTestId('bulk-tracking-list')).toBeInTheDocument();
    });
  });

  it('(f) full success replaces the parent with one tracked entry per queued layer (#2034), every layer taking the previewed layer\'s kind', async () => {
    mockCommitFanOut.mockResolvedValue(
      makeFanOutResponse([
        { layer_name: 'layer_a', status: 'queued' },
        { layer_name: 'layer_b', status: 'queued' },
        { layer_name: 'layer_c', status: 'queued' },
      ]) as never,
    );

    // makeMultiLayerPreview previews layer_a with geometry_type 'Point' — no
    // per-layer signal exists for layer_b/layer_c, so all three take that.
    await driveToReview(makeMultiLayerPreview(3));

    const entries = screen.getAllByTestId(/^entry-/);
    const entryId = entries[0].getAttribute('data-testid')!.replace('entry-', '');

    await act(async () => {
      screen.getByTestId(`ingest-all-${entryId}`).click();
    });

    await waitFor(() => {
      expect(screen.getByTestId('bulk-tracking-list')).toBeInTheDocument();
    });

    // BulkTrackingList must track each layer's OWN new_job_id, not the
    // parent job — the parent settles 'fanned_out' with no dataset_id, which
    // is why the batch summary previously stayed at 0 (#2034).
    expect(screen.queryByTestId('tracked-job-1')).not.toBeInTheDocument();
    expect(screen.getByTestId('tracked-new-layer_a')).toBeInTheDocument();
    expect(screen.getByTestId('tracked-new-layer_b')).toBeInTheDocument();
    expect(screen.getByTestId('tracked-new-layer_c')).toBeInTheDocument();

    // A spatial previewed layer (layer_a, geometry_type 'Point') is the best
    // available proxy for the others — every layer takes its kind.
    expect(screen.getByTestId('tracked-new-layer_a')).toHaveAttribute('data-kind', 'vector');
    expect(screen.getByTestId('tracked-new-layer_b')).toHaveAttribute('data-kind', 'vector');
    expect(screen.getByTestId('tracked-new-layer_c')).toHaveAttribute('data-kind', 'vector');
  });

  it('(g) a non-spatial previewed layer makes every fanned-out layer table', async () => {
    mockCommitFanOut.mockResolvedValue(
      makeFanOutResponse([
        { layer_name: 'layer_a', status: 'queued' },
        { layer_name: 'layer_b', status: 'queued' },
        { layer_name: 'layer_c', status: 'queued' },
      ]) as never,
    );

    // layer_a (previewed) has no geometry_type — an Excel workbook sheet or
    // a GPKG attributes table — so every layer proxies off it as 'table'.
    await driveToReview({ ...makeMultiLayerPreview(3), geometry_type: null });

    const entries = screen.getAllByTestId(/^entry-/);
    const entryId = entries[0].getAttribute('data-testid')!.replace('entry-', '');

    await act(async () => {
      screen.getByTestId(`ingest-all-${entryId}`).click();
    });

    await waitFor(() => {
      expect(screen.getByTestId('bulk-tracking-list')).toBeInTheDocument();
    });

    expect(screen.getByTestId('tracked-new-layer_a')).toHaveAttribute('data-kind', 'table');
    expect(screen.getByTestId('tracked-new-layer_b')).toHaveAttribute('data-kind', 'table');
    expect(screen.getByTestId('tracked-new-layer_c')).toHaveAttribute('data-kind', 'table');
  });

  it('(e) network failure in commitFanOut → all layers shown as failed in modal', async () => {
    mockCommitFanOut.mockRejectedValue(new Error('Network error'));

    await driveToReview(makeMultiLayerPreview(2));

    const entries = screen.getAllByTestId(/^entry-/);
    const entryId = entries[0].getAttribute('data-testid')!.replace('entry-', '');

    await act(async () => {
      screen.getByTestId(`ingest-all-${entryId}`).click();
    });

    // Modal opens showing all failed
    await waitFor(() => {
      expect(screen.getByText('Multi-layer ingest results')).toBeInTheDocument();
    });

    // 0 succeeded, 2 failed
    expect(screen.getByText('0 succeeded, 2 failed.')).toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// import-multilayer-ux (PR #1685): "Import All with Defaults" must thread the
// layer selected in the review picker into the default-import path too — the
// bulk commit previously always omitted layer_name, so the backend fell back
// to the first layer regardless of what the review row showed as selected.
// ---------------------------------------------------------------------------

describe('UploadForm — "Import All with Defaults" threads the selected layer', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    // UploadForm drives uploads through the module-scoped
    // upload-session singleton. Test (a) deliberately leaves its entry
    // in the session (single-layer fan-out is a no-op), which would
    // otherwise be ADOPTED by the next test's render() in place of its own
    // fresh drop.
    clearUploadBatch();
  });

  it('passes layer_name for a multi-layer entry', async () => {
    mockCommitImport.mockResolvedValue({} as never);

    await driveToReview(makeMultiLayerPreview(2));

    await act(async () => {
      screen.getByTestId('commit-all').click();
    });

    await waitFor(() => {
      expect(mockCommitImport).toHaveBeenCalledTimes(1);
    });

    const [jobId, request] = mockCommitImport.mock.calls[0];
    expect(jobId).toBe('job-1');
    expect(request).toMatchObject({ layer_name: 'layer_a' });
  });

  it('omits layer_name for a single-layer entry', async () => {
    mockCommitImport.mockResolvedValue({} as never);

    await driveToReview(makeSingleLayerPreview());

    await act(async () => {
      screen.getByTestId('commit-all').click();
    });

    await waitFor(() => {
      expect(mockCommitImport).toHaveBeenCalledTimes(1);
    });

    const [, request] = mockCommitImport.mock.calls[0];
    expect(request).not.toHaveProperty('layer_name');
  });
});
