/**
 * A STAC import must survive the form unmounting.
 *
 * The Import page renders tabs conditionally, so switching away mid-import
 * unmounts StacImportForm. `importStacItems` keeps running server-side and
 * creates datasets SYNCHRONOUSLY (no job id — see
 * api/stac-import-session.ts's module docstring for how this tab differs
 * from the Service tab).
 * An unmount mid-request loses the created/skipped/error counts even though
 * the datasets it created are real; this session protects that response.
 * Mirrors UrlImportForm.unmount.test.tsx for this tab's shape.
 */
import { StrictMode, act } from 'react';
import { createRoot } from 'react-dom/client';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router';
import { TooltipProvider } from '@/components/ui/tooltip';
import { render, screen, waitFor } from '@/test/test-utils';
import { changeTestLanguage } from '@/test/i18n';
import userEvent from '@testing-library/user-event';
import { toast } from 'sonner';
import { StacImportForm } from '../StacImportForm';
import * as stacImportSession from '@/api/stac-import-session';
import { clearStacImport, peekStacImport } from '@/api/stac-import-session';
import { useAuthStore } from '@/stores/auth-store';
import type { StacItemSummary, UserResponse } from '@/types/api';

const mockConnectStac = vi.fn();
const mockFetchStacCollections = vi.fn();
const mockSearchStacItems = vi.fn();
const mockImportStacItems = vi.fn();
const mockFetchStacAssetSizes = vi.fn();

vi.mock('@/api/stac', () => ({
  connectStac: (...args: unknown[]) => mockConnectStac(...args),
  fetchStacCollections: (...args: unknown[]) => mockFetchStacCollections(...args),
  searchStacItems: (...args: unknown[]) => mockSearchStacItems(...args),
  importStacItems: (...args: unknown[]) => mockImportStacItems(...args),
  fetchStacAssetSizes: (...args: unknown[]) =>
    mockFetchStacAssetSizes(...args) ?? Promise.resolve({ sizes: [] }),
}));

vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) => {
      if (!opts) return key;
      let result = key;
      for (const [k, v] of Object.entries(opts)) {
        result = result.replace(`{{${k}}}`, String(v));
      }
      return result;
    },
    i18n: { language: 'en' },
  }),
}));

function makeItem(overrides: Partial<StacItemSummary> & { id: string }): StacItemSummary {
  return {
    collection: 'test-col',
    item_href: null,
    title: overrides.id,
    bbox: null,
    datetime: null,
    datetime_start: null,
    datetime_end: null,
    epsg: null,
    gsd: null,
    cloud_cover: null,
    data_asset_href: 'https://example.com/data.tif',
    data_asset_type: 'image/tiff; application=geotiff; profile=cloud-optimized',
    data_asset_key: 'data',
    data_asset_size_bytes: null,
    data_asset_import_refusal: null,
    thumbnail_href: null,
    asset_count: 1,
    ...overrides,
  };
}

const ITEM = makeItem({ id: 'flow-item-1' });

/** Drive the wizard from idle through the confirm step, item selected. */
async function driveToConfirmStep({ withSearchState = false } = {}) {
  const user = userEvent.setup();

  mockConnectStac.mockResolvedValue({
    id: 'test-catalog',
    title: 'Test Catalog',
    description: '',
    stac_version: '1.0.0',
    conforms_to: [],
    url: 'https://example.com/stac',
  });
  mockFetchStacCollections.mockResolvedValue({
    collections: [
      {
        id: 'test-col',
        title: 'Test Collection',
        description: 'A test collection',
        license: null,
        keywords: [],
        bbox: null,
        temporal_start: null,
        temporal_end: null,
        item_count: null,
      },
    ],
  });
  mockSearchStacItems.mockResolvedValue({
    items: [ITEM],
    matched: withSearchState ? 2 : 1,
    returned: 1,
    next_page: withSearchState ? { cursor: 'cursor-2' } : null,
  });

  const view = render(<StacImportForm />);

  const urlInput = screen.getByRole('textbox');
  await user.type(urlInput, 'https://example.com/stac');
  await user.click(screen.getByRole('button', { name: /connect/i }));
  await waitFor(() => screen.getByText('Test Collection'));
  await user.click(screen.getByText('Test Collection'));
  await waitFor(() => screen.getByText(ITEM.title));

  if (withSearchState) {
    await user.type(screen.getByLabelText('stac.filterStart'), '2024-01-01');
    await user.click(screen.getByRole('button', { name: 'stac.filterApply' }));
    await waitFor(() => expect(mockSearchStacItems).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.getByRole('button', { name: 'stac.filterApply' })).toBeEnabled());
  }

  const itemCheckbox = screen.getAllByRole('checkbox')[1];
  await user.click(itemCheckbox);
  await user.click(screen.getByRole('button', { name: /stac.importItems/i }));
  await waitFor(() => expect(screen.getByText('stac.confirm.title')).toBeInTheDocument());

  return { user, view };
}

const initialAuthState = useAuthStore.getState();

beforeEach(() => {
  vi.clearAllMocks();
  clearStacImport();
  useAuthStore.setState(initialAuthState, true);
});

afterEach(async () => {
  await changeTestLanguage('en');
  clearStacImport();
  useAuthStore.setState(initialAuthState, true);
});

describe('StacImportForm unmount survival', () => {
  test('a result returned while unmounted is captured', async () => {
    let resolveImport!: (v: unknown) => void;
    mockImportStacItems.mockReturnValue(
      new Promise((resolve) => {
        resolveImport = resolve;
      }),
    );

    const { user, view } = await driveToConfirmStep();
    await user.click(screen.getByRole('button', { name: /stac\.confirm\.confirmImport/i }));
    await waitFor(() => expect(mockImportStacItems).toHaveBeenCalledTimes(1));

    // Switch tabs: the Import page unmounts the form.
    view.unmount();

    // The server finishes anyway.
    resolveImport({
      created: 1,
      skipped: 0,
      errors: 0,
      results: [{ item_id: 'flow-item-1', dataset_id: 'ds-1', status: 'created', error: null }],
    });

    await waitFor(() => expect(peekStacImport()?.status).toBe('fulfilled'));
    expect(peekStacImport()?.result?.created).toBe(1);
  });

  test('remount adopts the in-flight import instead of starting a second one', async () => {
    mockImportStacItems.mockReturnValue(new Promise(() => {}));

    const { user, view } = await driveToConfirmStep();
    await user.click(screen.getByRole('button', { name: /stac\.confirm\.confirmImport/i }));
    await waitFor(() => expect(mockImportStacItems).toHaveBeenCalledTimes(1));

    view.unmount();
    render(<StacImportForm />);

    // Still exactly one server-side import, and the remounted form shows the
    // in-flight spinner rather than the idle URL form.
    expect(mockImportStacItems).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(screen.getByText('stac.importing')).toBeInTheDocument());
  });

  test('a failure while unmounted settles the session and does not resume', async () => {
    let rejectImport!: (e: unknown) => void;
    mockImportStacItems.mockReturnValue(
      new Promise((_resolve, reject) => {
        rejectImport = reject;
      }),
    );

    const { user, view } = await driveToConfirmStep();
    await user.click(screen.getByRole('button', { name: /stac\.confirm\.confirmImport/i }));
    await waitFor(() => expect(mockImportStacItems).toHaveBeenCalledTimes(1));

    view.unmount();
    rejectImport(new Error('boom'));

    // The rejection is handled at module scope (marked handled in
    // startStacImport), so it never surfaces as an unhandled rejection.
    await waitFor(() => expect(peekStacImport()?.status).toBe('rejected'));

    // Remounting can't rebuild the collection/item list this step needs
    // (only the import response is sessioned), so it degrades to the idle
    // URL form with the failure surfaced, and clears the session — the
    // graceful-degradation path documented in the component.
    render(<StacImportForm />);
    await waitFor(() => expect(screen.getByRole('textbox')).toBeInTheDocument());
    expect(peekStacImport()).toBeNull();
  });

  test('successful import releases the session', async () => {
    mockImportStacItems.mockResolvedValue({
      created: 1,
      skipped: 0,
      errors: 0,
      results: [{ item_id: 'flow-item-1', dataset_id: 'ds-1', status: 'created', error: null }],
    });

    const { user } = await driveToConfirmStep();
    expect(peekStacImport()).toBeNull(); // not started until confirmed

    await user.click(screen.getByRole('button', { name: /stac\.confirm\.confirmImport/i }));
    await waitFor(() => expect(screen.getByText('stac.importComplete')).toBeInTheDocument());

    expect(peekStacImport()).toBeNull();
  });

  test('each created dataset links to its page on the completion screen', async () => {
    mockImportStacItems.mockResolvedValue({
      created: 1,
      skipped: 0,
      errors: 0,
      results: [{ item_id: 'flow-item-1', dataset_id: 'ds-1', status: 'created', error: null }],
    });

    const { user } = await driveToConfirmStep();
    await user.click(screen.getByRole('button', { name: /stac\.confirm\.confirmImport/i }));
    await waitFor(() => expect(screen.getByText('stac.importComplete')).toBeInTheDocument());

    expect(screen.getByRole('link', { name: 'bulk.openDataset' })).toHaveAttribute('href', '/datasets/ds-1');
  });

  // The session used to restore only `importResult` on
  // adoption, so "Back to Results" (which sets `step` back to 'items')
  // rendered nothing — that branch guards on `selectedCollection` and
  // `catalogInfo`, both null on a fresh mount. The session now carries the
  // search context captured when the import started, restored alongside
  // the result.
  test('an adopted result still supports "Back to Results", showing the same items', async () => {
    let resolveImport!: (v: unknown) => void;
    mockImportStacItems.mockReturnValue(
      new Promise((resolve) => {
        resolveImport = resolve;
      }),
    );

    const { user, view } = await driveToConfirmStep();
    await user.click(screen.getByRole('button', { name: /stac\.confirm\.confirmImport/i }));
    await waitFor(() => expect(mockImportStacItems).toHaveBeenCalledTimes(1));

    // Switch tabs while the import is still in flight — a manually-settled
    // promise guarantees this mount never sees the resolution itself, so
    // the NEXT mount is the one that has to adopt the result.
    view.unmount();
    resolveImport({
      created: 1,
      skipped: 0,
      errors: 0,
      results: [{ item_id: 'flow-item-1', dataset_id: 'ds-1', status: 'created', error: null }],
    });
    await waitFor(() => expect(peekStacImport()?.status).toBe('fulfilled'));

    render(<StacImportForm />);
    await waitFor(() => expect(screen.getByText('stac.importComplete')).toBeInTheDocument());

    await user.click(screen.getByText('stac.backToResults'));

    // The items step renders again, with the same collection and result the
    // session captured at import time — not the empty URL form the missing
    // context used to fall through to.
    await waitFor(() => expect(screen.getByText(ITEM.title)).toBeInTheDocument());
    expect(screen.getByText('Test Collection')).toBeInTheDocument();

    // One level further back — the collections
    // breadcrumb — used to render an empty list, because `collections`
    // was not part of the restored context (only `selectedCollection`
    // was). Clicking through has to show the catalog's real collection,
    // not the "no collections" empty state.
    await user.click(screen.getByText('stac.collections'));
    await waitFor(() => expect(screen.getByText('Test Collection')).toBeInTheDocument());
    expect(screen.queryByText('stac.noCollections')).not.toBeInTheDocument();
  });

  test('"Back to Results" restores the filters and the Load more cursor', async () => {
    let resolveImport!: (v: unknown) => void;
    mockImportStacItems.mockReturnValue(
      new Promise((resolve) => {
        resolveImport = resolve;
      }),
    );

    const { user, view } = await driveToConfirmStep({ withSearchState: true });
    await user.click(screen.getByRole('button', { name: /stac\.confirm\.confirmImport/i }));
    await waitFor(() => expect(mockImportStacItems).toHaveBeenCalledTimes(1));

    view.unmount();
    resolveImport({
      created: 1,
      skipped: 0,
      errors: 0,
      results: [{ item_id: 'flow-item-1', dataset_id: 'ds-1', status: 'created', error: null }],
    });
    await waitFor(() => expect(peekStacImport()?.status).toBe('fulfilled'));

    render(<StacImportForm />);
    await waitFor(() => expect(screen.getByText('stac.importComplete')).toBeInTheDocument());
    await user.click(screen.getByText('stac.backToResults'));

    await waitFor(() => expect(screen.getByLabelText('stac.filterStart')).toHaveValue('2024-01-01'));
    mockSearchStacItems.mockClear();
    mockSearchStacItems.mockResolvedValue({ items: [], matched: 1, returned: 0, next_page: null });
    await user.click(screen.getByRole('button', { name: 'stac.loadMore' }));

    await waitFor(() => expect(mockSearchStacItems).toHaveBeenCalledTimes(1));
    expect(mockSearchStacItems.mock.calls[0][0]).toMatchObject({
      datetime_range: '2024-01-01T00:00:00Z/..',
      next_page: { cursor: 'cursor-2' },
    });
  });

  // The app renders under React.StrictMode (main.tsx),
  // whose dev-mode effect replay (setup, cleanup, setup) used to register
  // TWO settlement handlers on the same session promise, because the
  // adoption effect had no cleanup of its own — only mountedRef did, and
  // both handler closures read the same (still-true) mountedRef. Fixed
  // with a per-effect-instance `cancelled` flag set in the effect's own
  // cleanup.
  //
  // Rendered via a raw `createRoot` + `act()` here rather than
  // `@/test/test-utils`'s `render` — verified directly (a throwaway probe
  // component logging from its effect) that RTL's `render()` does not
  // reproduce StrictMode's setup/cleanup/setup replay in this test
  // environment (only one setup fires), while a bare `createRoot` root
  // does (setup, cleanup, setup, in that order). The raw path is what
  // actually exercises the bug this test is for.
  test('StrictMode does not duplicate the settlement handler on an adopted import', async () => {
    let resolveImport!: (v: unknown) => void;
    mockImportStacItems.mockReturnValue(
      new Promise((resolve) => {
        resolveImport = resolve;
      }),
    );

    const { user, view } = await driveToConfirmStep();
    await user.click(screen.getByRole('button', { name: /stac\.confirm\.confirmImport/i }));
    await waitFor(() => expect(mockImportStacItems).toHaveBeenCalledTimes(1));

    view.unmount();

    // clearStacImport is the session-side state write the settlement
    // handler makes — a second, undead handler instance would call it a
    // second time, the same duplication that produces the second toast.
    const clearSpy = vi.spyOn(stacImportSession, 'clearStacImport');

    // The ADOPTING mount is the one under StrictMode — its dev-mode replay
    // is what doubles the handler if the cancellation guard is missing.
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
    const container = document.body.appendChild(document.createElement('div'));
    const root = createRoot(container);
    try {
      act(() => {
        root.render(
          <StrictMode>
            <QueryClientProvider client={queryClient}>
              <TooltipProvider>
                <MemoryRouter>
                  <StacImportForm />
                </MemoryRouter>
              </TooltipProvider>
            </QueryClientProvider>
          </StrictMode>,
        );
      });

      resolveImport({
        created: 1,
        skipped: 0,
        errors: 0,
        results: [{ item_id: 'flow-item-1', dataset_id: 'ds-1', status: 'created', error: null }],
      });

      await waitFor(() => expect(screen.getByText('stac.importComplete')).toBeInTheDocument());

      // One toast (not two) and one session-clearing state write (not two).
      expect(vi.mocked(toast.success)).toHaveBeenCalledTimes(1);
      expect(clearSpy).toHaveBeenCalledTimes(1);
    } finally {
      act(() => {
        root.unmount();
      });
      container.remove();
      clearSpy.mockRestore();
    }
  });

  test('a different identity does not adopt the import', async () => {
    useAuthStore.setState({ token: 't1', user: { id: 'user-1' } as UserResponse });
    mockImportStacItems.mockReturnValue(new Promise(() => {}));

    const { user, view } = await driveToConfirmStep();
    await user.click(screen.getByRole('button', { name: /stac\.confirm\.confirmImport/i }));
    await waitFor(() => expect(mockImportStacItems).toHaveBeenCalledTimes(1));
    view.unmount();

    // A different identity signs in before the next mount.
    useAuthStore.setState({ token: 't2', user: { id: 'user-2' } as UserResponse });

    render(<StacImportForm />);

    // No adoption: the second identity sees the idle URL form, and does not
    // start a second import against the first identity's abandoned request.
    await waitFor(() => expect(screen.getByRole('textbox')).toBeInTheDocument());
    expect(mockImportStacItems).toHaveBeenCalledTimes(1);
    expect(peekStacImport()).toBeNull();
  });

  test.each([
    ['Dataset quota exceeded', 'Se superaría el límite compartido de conjuntos de datos.'],
    ['import_failed', 'stac.itemErrorImportFailed'],
    ['too_long', 'stac.itemErrorTooLong'],
  ])('the per-item failure code %s renders as its translated text', async (code, key) => {
    await changeTestLanguage('es');
    mockImportStacItems.mockResolvedValue({
      created: 0,
      skipped: 0,
      errors: 1,
      results: [{ item_id: 'flow-item-1', dataset_id: null, status: 'error', error: code }],
    });

    const { user } = await driveToConfirmStep();
    await user.click(screen.getByRole('button', { name: /stac\.confirm\.confirmImport/i }));

    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(key));
    expect(await screen.findByText(key)).toBeInTheDocument();
    expect(screen.queryByText(code)).not.toBeInTheDocument();
  });
});
