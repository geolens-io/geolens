import { act, fireEvent, render, screen, waitFor } from '@/test/test-utils';
import userEvent from '@testing-library/user-event';
import { ApiError } from '@/api/client';
import { streamChatMessage } from '@/api/maps';
import { useAIAvailability } from '@/hooks/use-ai-availability';
import { useEphemeralLayers } from '@/components/builder/hooks/use-ephemeral-layers';
import { QueryResultTable, ViewerChatPanel } from '../ViewerChatPanel';
import type { MapLayerResponse } from '@/types/api';

// scrollIntoView is not available in jsdom
Element.prototype.scrollIntoView = vi.fn();

vi.mock('@/api/maps', () => ({ streamChatMessage: vi.fn() }));
vi.mock('@/hooks/use-ai-availability', () => ({ useAIAvailability: vi.fn() }));
vi.mock('@/components/builder/hooks/use-ephemeral-layers', () => ({ useEphemeralLayers: vi.fn() }));

const mockStream = vi.mocked(streamChatMessage);
const mockAvailability = vi.mocked(useAIAvailability);
const mockEphemeral = vi.mocked(useEphemeralLayers);
const handleQueryResult = vi.fn();

function setAvailable(available: boolean) {
  // Only the isAIAvailable field is read by the component.
  mockAvailability.mockReturnValue({ isAIAvailable: available } as ReturnType<typeof useAIAvailability>);
}

/** One overlay feature. overlay completeness is judged
 *  against row_count, so a fixture's feature COUNT is now load-bearing. */
function feature() {
  return { type: 'Feature', geometry: { type: 'Point', coordinates: [-73.9, 40.8] }, properties: {} };
}

function renderPanel() {
  const mapInstanceRef = { current: null };
  return render(
    <ViewerChatPanel mapId="map-1" layers={[] as MapLayerResponse[]} mapInstanceRef={mapInstanceRef} />,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  mockEphemeral.mockReturnValue({
    ephemeralResult: null,
    handleQueryResult,
    handleDismissEphemeral: vi.fn(),
  });
});

describe('ViewerChatPanel', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('publishes the launcher lift while the launcher shows and clears it when opened or hidden', async () => {
    const lift = () => document.documentElement.style.getPropertyValue('--floating-dock-lift');
    setAvailable(true);
    renderPanel();
    expect(lift()).not.toBe('');
    await userEvent.click(screen.getByRole('button', { name: /ask ai/i }));
    expect(lift()).toBe('');
  });

  it('marks the open panel, so the feature popup steps aside for it', async () => {
    setAvailable(true);
    renderPanel();
    await userEvent.click(screen.getByRole('button', { name: /ask ai/i }));
    expect(screen.getByRole('dialog')).toHaveAttribute('data-map-panel');
  });

  it('publishes no lift when no AI provider is available', () => {
    setAvailable(false);
    renderPanel();
    expect(document.documentElement.style.getPropertyValue('--floating-dock-lift')).toBe('');
  });

  it('shows a dismissible query-result badge when the overlay is active', async () => {
    setAvailable(true);
    const handleDismissEphemeral = vi.fn();
    mockEphemeral.mockReturnValue({
      ephemeralResult: {
        geojson: {
          type: 'FeatureCollection',
          features: [
            { type: 'Feature', geometry: { type: 'Point', coordinates: [0, 0] }, properties: {} },
            { type: 'Feature', geometry: { type: 'Point', coordinates: [1, 1] }, properties: {} },
          ],
        },
        bbox: [0, 0, 1, 1],
      },
      handleQueryResult,
      handleDismissEphemeral,
    });

    renderPanel();

    // The badge labels analysis previews as well as query
    // results, so its copy is operation-neutral ("Result", not "Query result").
    expect(screen.getByText(/Result/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Dismiss result' }));
    expect(handleDismissEphemeral).toHaveBeenCalled();
  });

  it('renders nothing when AI is unavailable (anon / no use_ai_chat)', () => {
    setAvailable(false);
    renderPanel();
    expect(screen.queryByRole('button', { name: 'Ask AI' })).toBeNull();
  });

  it.each([156, 520])('returns focus on Escape and keeps the draft with %ipx of room', async (height) => {
    vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockReturnValue(height);
    setAvailable(true);
    const user = userEvent.setup();
    renderPanel();
    await user.click(screen.getByRole('button', { name: 'Ask AI' }));
    await waitFor(() => expect(screen.getByRole('textbox')).toHaveFocus());
    await user.keyboard('How many points?{Escape}');
    expect(screen.queryByRole('dialog')).toBeNull();
    await waitFor(() => expect(screen.getByRole('button', { name: 'Ask AI' })).toHaveFocus());
    await user.keyboard('{Enter}');
    expect(screen.getByRole('textbox')).toHaveValue('How many points?');
    await user.click(screen.getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Ask AI' })).toHaveFocus());
    expect(mockStream).not.toHaveBeenCalled();
  });

  function mockDockResize() {
    let resize: () => void;
    vi.stubGlobal('ResizeObserver', class {
      constructor(callback: () => void) { resize = callback; }
      observe() {}
      disconnect() {}
    });
    const height = vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockReturnValue(320);
    return () => {
      height.mockImplementation(function (this: HTMLElement) {
        return this.getAttribute('role') === 'log' ? 400 : 120;
      });
      act(() => resize());
    };
  }

  it.each([
    { scrollTop: 250, expected: 250 },
    { scrollTop: 800, expected: 600 },
  ])('preserves transcript position from $scrollTop when focused chat becomes modal', async ({ scrollTop, expected }) => {
    const shrinkDock = mockDockResize();
    setAvailable(true);
    mockStream.mockImplementation(async function* () {
      yield { event: 'done', data: { explanation: 'Map details. '.repeat(100) } };
    });
    const user = userEvent.setup();
    renderPanel();
    await user.click(screen.getByRole('button', { name: 'Ask AI' }));
    await user.type(screen.getByRole('textbox'), 'Details?{Enter}');
    await screen.findByText(/Map details/);
    await user.click(screen.getByRole('textbox'));

    const log = screen.getByRole('log');
    vi.spyOn(HTMLElement.prototype, 'scrollHeight', 'get').mockReturnValue(1000);
    Object.defineProperty(log, 'clientHeight', { value: 200 });
    log.scrollTop = scrollTop;
    fireEvent.scroll(log);

    shrinkDock();
    expect(screen.getByRole('log').scrollTop).toBe(expected);
  });

  it.each([true, false])('keeps the draft when the dock shrinks with chat focused: %s', async (focused) => {
    const shrinkDock = mockDockResize();
    setAvailable(true);
    const user = userEvent.setup();
    render(<button>Map data</button>);
    renderPanel();
    const launcher = screen.getByRole('button', { name: 'Map data' });
    await user.click(screen.getByRole('button', { name: 'Ask AI' }));
    await waitFor(() => expect(screen.getByRole('textbox')).toHaveFocus());
    await user.keyboard('How many points?');
    if (!focused) await user.click(launcher);

    shrinkDock();
    if (!focused) {
      expect(launcher).toHaveFocus();
      await user.click(screen.getByRole('button', { name: 'Ask AI' }));
    }
    expect(screen.queryByRole('button', { name: 'Map data' })).toBeNull();
    expect(screen.getByRole('textbox')).toHaveFocus();
    expect(screen.getByRole('textbox')).toHaveValue('How many points?');
    expect(mockStream).not.toHaveBeenCalled();
  });

  it('opens the panel and streams a read-only answer', async () => {
    setAvailable(true);
    mockStream.mockImplementation(async function* () {
      yield { event: 'token', data: { text: 'You are viewing read-only.' } };
      yield { event: 'done', data: { explanation: 'You are viewing read-only.' } };
    });

    renderPanel();
    await userEvent.click(screen.getByRole('button', { name: 'Ask AI' }));

    const input = screen.getByPlaceholderText('Ask about this map...');
    await userEvent.type(input, 'what is here?');
    await userEvent.click(screen.getByRole('button', { name: 'Send' }));

    await screen.findByText('You are viewing read-only.');
    expect(mockStream).toHaveBeenCalledWith('map-1', 'what is here?', [], expect.any(String), [], expect.any(AbortSignal));
  });

  it('flies the map to a show_query_result and renders its table', async () => {
    setAvailable(true);
    mockStream.mockImplementation(async function* () {
      yield {
        event: 'actions',
        data: {
          actions: [
            {
              type: 'show_query_result',
              geojson: { type: 'FeatureCollection', features: [feature()] },
              bbox: [-1, -1, 1, 1],
              rows: [['Alpha', 10]],
              columns: ['name', 'count'],
              row_count: 1,
            },
          ],
        },
      };
      yield { event: 'done', data: { explanation: 'Found 1 result.' } };
    });

    renderPanel();
    await userEvent.click(screen.getByRole('button', { name: 'Ask AI' }));
    await userEvent.type(screen.getByPlaceholderText('Ask about this map...'), 'count features');
    await userEvent.click(screen.getByRole('button', { name: 'Send' }));

    await screen.findByText('Found 1 result.');
    expect(handleQueryResult).toHaveBeenCalledWith(
      { type: 'FeatureCollection', features: [feature()] },
      [-1, -1, 1, 1],
      {},
    );
    expect(screen.getByText('Alpha')).toBeInTheDocument();
    expect(screen.getByText('1 row')).toBeInTheDocument();
  });

  // The viewer is the surface an embed or a shared link lands on,
  // so a silent truncation here reaches the widest audience. A clip reports no
  // source total, and requiring one would drop the flag before the badge sees it.
  it('forwards a cap that arrives without a total', async () => {
    setAvailable(true);
    mockStream.mockImplementation(async function* () {
      yield {
        event: 'actions',
        data: {
          actions: [
            {
              type: 'show_query_result',
              geojson: { type: 'FeatureCollection', features: [] },
              bbox: [-1, -1, 1, 1],
              truncated: true,
            },
          ],
        },
      };
      yield { event: 'done', data: { explanation: 'Clipped.' } };
    });

    renderPanel();
    await userEvent.click(screen.getByRole('button', { name: 'Ask AI' }));
    await userEvent.type(
      screen.getByPlaceholderText('Ask about this map...'),
      'clip the buildings',
    );
    await userEvent.click(screen.getByRole('button', { name: 'Send' }));

    await screen.findByText('Clipped.');
    expect(handleQueryResult).toHaveBeenCalledWith(
      { type: 'FeatureCollection', features: [] },
      [-1, -1, 1, 1],
      { truncated: true },
    );
  });

  // One feature per matched row is what "uncapped" means.
  // The server never emits an empty FeatureCollection (_extract_geojson returns
  // None when no row is mappable), so features:[] with row_count: 12 described
  // an impossible state that now reads, correctly, as a clipped overlay.
  it('forwards no truncation for an uncapped result', async () => {
    setAvailable(true);
    mockStream.mockImplementation(async function* () {
      yield {
        event: 'actions',
        data: {
          actions: [
            {
              type: 'show_query_result',
              geojson: { type: 'FeatureCollection', features: [feature()] },
              bbox: [-1, -1, 1, 1],
              row_count: 1,
            },
          ],
        },
      };
      yield { event: 'done', data: { explanation: 'Clipped.' } };
    });

    renderPanel();
    await userEvent.click(screen.getByRole('button', { name: 'Ask AI' }));
    await userEvent.type(
      screen.getByPlaceholderText('Ask about this map...'),
      'clip the buildings',
    );
    await userEvent.click(screen.getByRole('button', { name: 'Send' }));

    await screen.findByText('Clipped.');
    expect(handleQueryResult).toHaveBeenCalledWith(
      { type: 'FeatureCollection', features: [feature()] },
      [-1, -1, 1, 1],
      {},
    );
  });

  // The embed/shared-link surface must disclose a clipped overlay even when the
  // SQL row cap never bit: the server slices the FeatureCollection to its own
  // render budget afterwards, so `truncated: false` says nothing about it.
  it('discloses an overlay clipped below row_count even with truncated false', async () => {
    setAvailable(true);
    mockStream.mockImplementation(async function* () {
      yield {
        event: 'actions',
        data: {
          actions: [
            {
              type: 'show_query_result',
              geojson: { type: 'FeatureCollection', features: [feature()] },
              bbox: [-1, -1, 1, 1],
              truncated: false,
              row_count: 300,
            },
          ],
        },
      };
      yield { event: 'done', data: { explanation: 'Found 300.' } };
    });

    renderPanel();
    await userEvent.click(screen.getByRole('button', { name: 'Ask AI' }));
    await userEvent.type(
      screen.getByPlaceholderText('Ask about this map...'),
      'show me every park',
    );
    await userEvent.click(screen.getByRole('button', { name: 'Send' }));

    await screen.findByText('Found 300.');
    expect(handleQueryResult).toHaveBeenCalledWith(
      { type: 'FeatureCollection', features: [feature()] },
      [-1, -1, 1, 1],
      { truncated: true, totalCount: 300 },
    );
  });

  it('applies only the winning (last) query result — no stale flyover (#534)', async () => {
    setAvailable(true);
    mockStream.mockImplementation(async function* () {
      yield {
        event: 'actions',
        data: {
          actions: [
            // Superseded spatial result: its flyover must NOT fire...
            {
              type: 'show_query_result',
              geojson: { type: 'FeatureCollection', features: [] },
              bbox: [-1, -1, 1, 1],
              rows: [],
              columns: ['name'],
            },
            // ...the retried non-spatial result is what the table shows.
            { type: 'show_query_result', rows: [[496]], columns: ['count'], row_count: 1 },
          ],
        },
      };
      yield { event: 'done', data: { explanation: 'Counted on retry.' } };
    });

    renderPanel();
    await userEvent.click(screen.getByRole('button', { name: 'Ask AI' }));
    await userEvent.type(screen.getByPlaceholderText('Ask about this map...'), 'count features');
    await userEvent.click(screen.getByRole('button', { name: 'Send' }));

    await screen.findByText('Counted on retry.');
    expect(handleQueryResult).not.toHaveBeenCalled();
    expect(screen.getByText('496')).toBeInTheDocument();
  });

  it('clears the stale overlay when the winning result has no geometry (#676)', async () => {
    setAvailable(true);
    const handleDismissEphemeral = vi.fn();
    mockEphemeral.mockReturnValue({
      ephemeralResult: null,
      handleQueryResult,
      handleDismissEphemeral,
    });
    mockStream.mockImplementation(async function* () {
      yield {
        event: 'actions',
        // The geometry-less marker an empty run_analysis emits.
        data: { actions: [{ type: 'show_query_result', row_count: 0 }] },
      };
      yield { event: 'done', data: { explanation: 'Nothing found.' } };
    });

    renderPanel();
    await userEvent.click(screen.getByRole('button', { name: 'Ask AI' }));
    await userEvent.type(screen.getByPlaceholderText('Ask about this map...'), 'buffer the empty layer');
    await userEvent.click(screen.getByRole('button', { name: 'Send' }));

    await screen.findByText('Nothing found.');
    expect(handleDismissEphemeral).toHaveBeenCalled();
    expect(handleQueryResult).not.toHaveBeenCalled();
  });

  it('explains a model that needs the Responses API', async () => {
    setAvailable(true);
    mockStream.mockImplementation(async function* () {
      yield {
        event: 'error',
        data: { message: 'English server text', code: 'model_requires_responses_api' },
      };
    });

    renderPanel();
    await userEvent.click(screen.getByRole('button', { name: 'Ask AI' }));
    await userEvent.type(screen.getByPlaceholderText('Ask about this map...'), 'hi');
    await userEvent.click(screen.getByRole('button', { name: 'Send' }));

    await screen.findByText(
      "This site's AI model needs the OpenAI Responses API. Ask an administrator to turn it on or choose a different model.",
    );
  });

  it.each([
    [429, '10 per 1 minute', 'Too many questions in a short time. Wait a minute, then try again.'],
    [503, 'Selected LLM provider API key not configured', 'AI service is temporarily unavailable.'],
  ])('names the reason of a refusal (%s)', async (status, detail, message) => {
    setAvailable(true);
    // eslint-disable-next-line require-yield
    mockStream.mockImplementation(async function* () {
      throw new ApiError('refused', status, detail);
    });

    renderPanel();
    await userEvent.click(screen.getByRole('button', { name: 'Ask AI' }));
    await userEvent.type(screen.getByPlaceholderText('Ask about this map...'), 'hi');
    await userEvent.click(screen.getByRole('button', { name: 'Send' }));

    await screen.findByText(message);
  });

  it('says that an administrator switched AI off', async () => {
    setAvailable(true);
    mockStream.mockImplementation(async function* () {
      yield { event: 'error', data: { message: 'AI features are disabled by administrator', status: 403 } };
    });

    renderPanel();
    await userEvent.click(screen.getByRole('button', { name: 'Ask AI' }));
    await userEvent.type(screen.getByPlaceholderText('Ask about this map...'), 'hi');
    await userEvent.click(screen.getByRole('button', { name: 'Send' }));

    await screen.findByText('AI features are currently disabled');
  });

  it('shows a retry-able error bubble when the stream fails', async () => {
    setAvailable(true);
    // eslint-disable-next-line require-yield
    mockStream.mockImplementation(async function* () {
      throw new Error('boom');
    });

    renderPanel();
    await userEvent.click(screen.getByRole('button', { name: 'Ask AI' }));
    await userEvent.type(screen.getByPlaceholderText('Ask about this map...'), 'hi');
    await userEvent.click(screen.getByRole('button', { name: 'Send' }));

    await screen.findByText('Something went wrong. Please try again.');
    expect(screen.getByRole('button', { name: 'Retry' })).toBeInTheDocument();
  });
});

describe('QueryResultTable', () => {
  it('drops floating-point noise and keeps exact values in the cell title', () => {
    render(
      <QueryResultTable
        result={{
          columns: ['total_acres', 'mean_acres', 'id', 'precise', 'tiny'],
          rows: [[491.9000000000001, 56.025000000000006, 1234567890123456, 100000000000000.5, 3.0000000000000004e-7]],
          rowCount: 1,
          truncated: false,
        }}
      />,
    );

    expect(screen.getByRole('cell', { name: '491.9' })).toHaveAttribute('title', '491.9000000000001');
    expect(screen.getByRole('cell', { name: '56.025' })).toBeInTheDocument();
    expect(screen.getByRole('cell', { name: '1234567890123456' })).toBeInTheDocument();
    expect(screen.getByRole('cell', { name: '100000000000000' })).toHaveAttribute('title', '100000000000000.5');
    expect(screen.getByRole('cell', { name: '3e-7' })).toBeInTheDocument();
    expect(screen.queryByText('491.9000000000001')).not.toBeInTheDocument();
    expect(screen.queryByText('56.025000000000006')).not.toBeInTheDocument();
  });
});
