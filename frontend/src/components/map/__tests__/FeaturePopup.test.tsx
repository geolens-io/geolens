import { beforeEach, describe, it, expect, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@/test/test-utils';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import { ApiError } from '@/api/client';
import { useAuthStore } from '@/stores/auth-store';
import { FeaturePopup, type FeatureInfo } from '../FeaturePopup';

const flags = vi.hoisted(() => ({ getFeatureFlags: vi.fn() }));
vi.mock('@/api/settings', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/settings')>()),
  getFeatureFlags: flags.getFeatureFlags,
}));

function setMode(mode: string | 'fail') {
  if (mode === 'fail') flags.getFeatureFlags.mockRejectedValue(new Error('down'));
  else flags.getFeatureFlags.mockResolvedValue({ popup_media_loading: mode });
}

beforeEach(() => {
  setMode('always');
  useAuthStore.setState({ token: null });
  window.history.pushState({}, '', '/');
});

// ---------------------------------------------------------------------------
// rich-text / media rendering tests
// ---------------------------------------------------------------------------

// MapLibre's Popup component requires a real map context. For unit tests we
// just need the children to render — replace it with a passthrough wrapper.
vi.mock('@vis.gl/react-maplibre', () => ({
  Popup: ({ children }: { children: ReactNode }) => <div data-testid="popup">{children}</div>,
  useMap: () => ({}),
}));

function makeFeature(overrides: Partial<FeatureInfo> = {}): FeatureInfo {
  return {
    properties: { city: 'NYC', state: 'NY' },
    layerName: 'Test Layer',
    columnInfo: null,
    title: null,
    visibleFields: null,
    ...overrides,
  };
}

describe('FeaturePopup — EASY-11 rich-text rendering', () => {
  it('EASY-11 — text with embedded URL renders as text + anchor segments', () => {
    const features: FeatureInfo[] = [
      makeFeature({
        properties: { description: 'See https://example.com for details' },
        visibleFields: ['description'],
      }),
    ];
    render(<FeaturePopup longitude={0} latitude={0} features={features} onClose={vi.fn()} />);
    const anchor = screen.getByRole('link', { name: /https:\/\/example\.com/ });
    expect(anchor).toHaveAttribute('href', 'https://example.com');
    expect(anchor).toHaveAttribute('target', '_blank');
    expect(anchor).toHaveAttribute('rel', 'noopener noreferrer');
    // The surrounding cell should also contain the text "See "
    expect(screen.getByText(/See/)).toBeInTheDocument();
  });

  it('EASY-11 — image URL value renders a decorative <img> with src and lazy loading', async () => {
    const features: FeatureInfo[] = [
      makeFeature({
        properties: { photo: 'https://example.com/x.jpg' },
        visibleFields: ['photo'],
      }),
    ];
    const { container } = render(
      <FeaturePopup longitude={0} latitude={0} features={features} onClose={vi.fn()} />,
    );
    // The popup image is decorative (alt=""), so it is not
    // in the a11y tree and getByRole('img') no longer finds it. Query the DOM.
    await waitFor(() => expect(container.querySelector('img')).not.toBeNull());
    const img = container.querySelector('img')!;
    expect(img).toHaveAttribute('src', 'https://example.com/x.jpg');
    expect(img).toHaveAttribute('alt', '');
    expect(img).toHaveAttribute('loading', 'lazy');
    // Fallback anchor also present
    expect(screen.getByRole('link')).toHaveAttribute('href', 'https://example.com/x.jpg');
  });

  it('sends no referrer when loading an image from a feature attribute', async () => {
    render(
      <FeaturePopup
        longitude={0}
        latitude={0}
        features={[
          makeFeature({
            properties: { photo: 'https://example.com/x.jpg' },
            visibleFields: ['photo'],
          }),
        ]}
        onClose={vi.fn()}
      />,
    );
    await waitFor(() => expect(document.querySelector('img')).not.toBeNull());
    expect(document.querySelector('img')).toHaveAttribute('referrerpolicy', 'no-referrer');
  });

  it('EASY-11 — video URL value on this site renders a <video controls preload=metadata>', async () => {
    const features: FeatureInfo[] = [
      makeFeature({
        properties: { clip: `${window.location.origin}/media/x.mp4` },
        visibleFields: ['clip'],
      }),
    ];
    render(<FeaturePopup longitude={0} latitude={0} features={features} onClose={vi.fn()} />);
    await waitFor(() => expect(document.querySelector('video')).not.toBeNull());
    const video = document.querySelector('video');
    expect(video!.hasAttribute('controls')).toBe(true);
    expect(video).toHaveAttribute('preload', 'metadata');
  });

  it('offers only the link for a video on another host, which the page policy blocks', () => {
    render(
      <FeaturePopup
        longitude={0}
        latitude={0}
        features={[
          makeFeature({
            properties: { clip: 'https://example.com/x.mp4' },
            visibleFields: ['clip'],
          }),
        ]}
        onClose={vi.fn()}
      />,
    );
    const anchor = screen.getByRole('link', { name: 'https://example.com/x.mp4' });
    expect(anchor).toHaveAttribute('href', 'https://example.com/x.mp4');
    expect(document.querySelector('video')).toBeNull();
    expect(anchor).toHaveAttribute('rel', 'noopener noreferrer');
  });

  it('renders a YouTube URL value as a link without an iframe', () => {
    const features: FeatureInfo[] = [
      makeFeature({
        properties: { video: 'https://youtu.be/dQw4w9WgXcQ' },
        visibleFields: ['video'],
      }),
    ];
    const { container } = render(
      <FeaturePopup longitude={0} latitude={0} features={features} onClose={vi.fn()} />,
    );
    expect(container.querySelector('iframe')).toBeNull();
    const anchor = screen.getByRole('link', { name: 'https://youtu.be/dQw4w9WgXcQ' });
    expect(anchor).toHaveAttribute('href', 'https://youtu.be/dQw4w9WgXcQ');
    expect(anchor).toHaveAttribute('target', '_blank');
    expect(anchor).toHaveAttribute('rel', 'noopener noreferrer');
  });

  it('EASY-11 — plain URL value (no extension) renders as anchor (backward-compat regression pin)', () => {
    const features: FeatureInfo[] = [
      makeFeature({
        properties: { link: 'https://example.com' },
        visibleFields: ['link'],
      }),
    ];
    render(<FeaturePopup longitude={0} latitude={0} features={features} onClose={vi.fn()} />);
    const anchor = screen.getByRole('link');
    expect(anchor).toHaveAttribute('href', 'https://example.com');
    // Should NOT be plain text without a link
    expect(anchor.tagName).toBe('A');
  });

  it('EASY-11 — javascript: in a property value is escaped as text, no anchor created', () => {
    const features: FeatureInfo[] = [
      makeFeature({
        properties: { dangerous: 'javascript:alert(1)' },
        visibleFields: ['dangerous'],
      }),
    ];
    render(<FeaturePopup longitude={0} latitude={0} features={features} onClose={vi.fn()} />);
    // No anchor element should be rendered for XSS payloads
    expect(screen.queryByRole('link')).toBeNull();
    // The text content appears as plain text
    expect(screen.getByText('javascript:alert(1)')).toBeInTheDocument();
  });
});

describe('FeaturePopup keyboard activation', () => {
  it.each(['Enter', ' '])('leaves %j on the image link uncanceled without copying the value', async (key) => {
    userEvent.setup();
    const writeText = vi.spyOn(navigator.clipboard, 'writeText');
    render(
      <FeaturePopup
        longitude={0}
        latitude={0}
        features={[makeFeature({ properties: { photo: 'https://example.com/x.jpg' } })]}
        onClose={vi.fn()}
      />,
    );
    const anchor = screen.getByRole('link', { name: 'https://example.com/x.jpg' });
    anchor.focus();
    const activation = new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true });

    await act(async () => { fireEvent(anchor, activation); });

    expect(activation.defaultPrevented).toBe(false);
    expect(writeText).not.toHaveBeenCalled();
  });

  it.each(['Enter', ' '])('leaves %j on the rich-text link uncanceled without copying the value', async (key) => {
    userEvent.setup();
    const writeText = vi.spyOn(navigator.clipboard, 'writeText');
    render(
      <FeaturePopup
        longitude={0}
        latitude={0}
        features={[makeFeature({ properties: { description: 'See https://example.com/x.jpg for details' } })]}
        onClose={vi.fn()}
      />,
    );
    const anchor = screen.getByRole('link', { name: 'https://example.com/x.jpg' });
    anchor.focus();
    const activation = new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true });

    await act(async () => { fireEvent(anchor, activation); });

    expect(activation.defaultPrevented).toBe(false);
    expect(writeText).not.toHaveBeenCalled();
  });

  it('leaves Enter on the YouTube link uncanceled without copying the value', async () => {
    userEvent.setup();
    const writeText = vi.spyOn(navigator.clipboard, 'writeText');
    render(
      <FeaturePopup
        longitude={0}
        latitude={0}
        features={[makeFeature({ properties: { video: 'https://youtu.be/dQw4w9WgXcQ' } })]}
        onClose={vi.fn()}
      />,
    );
    const anchor = screen.getByRole('link', { name: 'https://youtu.be/dQw4w9WgXcQ' });
    anchor.focus();
    const enter = new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true });

    await act(async () => { fireEvent(anchor, enter); });

    expect(enter.defaultPrevented).toBe(false);
    expect(writeText).not.toHaveBeenCalled();
  });

  it.each(['Enter', ' '])('copies the value when the property row receives %j', async (key) => {
    userEvent.setup();
    const writeText = vi.spyOn(navigator.clipboard, 'writeText');
    render(
      <FeaturePopup
        longitude={0}
        latitude={0}
        features={[makeFeature({ properties: { video: 'https://youtu.be/dQw4w9WgXcQ' } })]}
        onClose={vi.fn()}
      />,
    );
    const row = screen.getByRole('button', { name: /Video/ });
    row.focus();
    const activation = new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true });

    await act(async () => { fireEvent(row, activation); });

    expect(activation.defaultPrevented).toBe(true);
    expect(writeText).toHaveBeenCalledExactlyOnceWith('https://youtu.be/dQw4w9WgXcQ');
  });
});

describe('FeaturePopup', () => {
  it('renders the title above the property table when set', () => {
    const features: FeatureInfo[] = [makeFeature({ title: 'New York' })];
    render(<FeaturePopup longitude={0} latitude={0} features={features} onClose={vi.fn()} />);
    expect(screen.getByText('New York')).toBeInTheDocument();
    expect(screen.getByText('NYC')).toBeInTheDocument();
  });

  it('renders only the title when visibleFields is [] (zero rows)', () => {
    const features: FeatureInfo[] = [
      makeFeature({ title: 'Just a title', visibleFields: [] }),
    ];
    render(<FeaturePopup longitude={0} latitude={0} features={features} onClose={vi.fn()} />);
    expect(screen.getByText('Just a title')).toBeInTheDocument();
    // Property values should NOT be rendered
    expect(screen.queryByText('NYC')).not.toBeInTheDocument();
  });

  it('renders configured fields absent from tile properties as "--" instead of dropping them', () => {
    // ST_AsMVT omits null-valued properties from the tile, so a configured
    // field can be missing from `properties` on the clicked feature.
    const features: FeatureInfo[] = [
      makeFeature({
        properties: { present: 'value' },
        visibleFields: ['present', 'missing_null_field'],
      }),
    ];
    render(<FeaturePopup longitude={0} latitude={0} features={features} onClose={vi.fn()} />);
    const cells = screen.getAllByRole('cell');
    expect(cells[0]).toHaveTextContent('Present');
    expect(cells[1]).toHaveTextContent('value');
    expect(cells[2]).toHaveTextContent('Missing Null Field');
    expect(cells[3]).toHaveTextContent('--');
  });

  it('hides configured fields absent from BOTH tile properties and the schema (stale config)', () => {
    // A reupload/rename can strand old names in visible_fields;
    // those stay hidden, while schema-present-but-null fields render '--'.
    const features: FeatureInfo[] = [
      makeFeature({
        properties: { present: 'value' },
        columnInfo: [
          { name: 'present', type: 'text' },
          { name: 'null_but_in_schema', type: 'text' },
        ],
        visibleFields: ['present', 'null_but_in_schema', 'stale_removed_column'],
      }),
    ];
    render(<FeaturePopup longitude={0} latitude={0} features={features} onClose={vi.fn()} />);
    const cells = screen.getAllByRole('cell');
    expect(cells).toHaveLength(4); // two rows only — stale field hidden
    expect(cells[0]).toHaveTextContent('Present');
    expect(cells[2]).toHaveTextContent('Null But In Schema');
    expect(cells[3]).toHaveTextContent('--');
    expect(screen.queryByText('Stale Removed Column')).not.toBeInTheDocument();
  });

  it('empty properties on a dataset WITH columns show the zoom hint, not "No attributes"', () => {
    // z<10 tiles strip attribute columns unless opted in via cols= — the
    // all-fields default opts nothing in, so properties arrive empty.
    const features: FeatureInfo[] = [
      makeFeature({
        properties: {},
        columnInfo: [{ name: 'borough', type: 'text' }],
        visibleFields: null,
        zoomAtClick: 8,
      }),
    ];
    render(<FeaturePopup longitude={0} latitude={0} features={features} onClose={vi.fn()} />);
    expect(screen.getByText('No attributes at this zoom')).toBeInTheDocument();
  });

  it('all-null feature clicked ABOVE the attribute budget shows "No attributes", not the zoom hint', () => {
    // At z>=10 tiles carry every column; an empty property set means the
    // values genuinely are all null — zooming cannot reveal anything.
    const features: FeatureInfo[] = [
      makeFeature({
        properties: {},
        columnInfo: [{ name: 'borough', type: 'text' }],
        visibleFields: null,
        zoomAtClick: 12,
      }),
    ];
    render(<FeaturePopup longitude={0} latitude={0} features={features} onClose={vi.fn()} />);
    expect(screen.getByText('No attributes')).toBeInTheDocument();
    expect(screen.queryByText('No attributes at this zoom')).not.toBeInTheDocument();
  });

  it('empty properties on a column-less dataset still show "No attributes"', () => {
    const features: FeatureInfo[] = [
      makeFeature({ properties: {}, columnInfo: null, visibleFields: null }),
    ];
    render(<FeaturePopup longitude={0} latitude={0} features={features} onClose={vi.fn()} />);
    expect(screen.getByText('No attributes')).toBeInTheDocument();
  });

  it('title-only mode (visibleFields []) never shows the zoom hint, even with columnInfo present', () => {
    // [] is the intentional "title only" contract — the zoom
    // hint is for the all-fields (null) case only.
    const features: FeatureInfo[] = [
      makeFeature({
        title: 'Just a title',
        properties: {},
        columnInfo: [{ name: 'borough', type: 'text' }],
        visibleFields: [],
      }),
    ];
    render(<FeaturePopup longitude={0} latitude={0} features={features} onClose={vi.fn()} />);
    expect(screen.getByText('Just a title')).toBeInTheDocument();
    expect(screen.queryByText('No attributes at this zoom')).not.toBeInTheDocument();
  });

  it('honors visible_fields ordering', () => {
    const features: FeatureInfo[] = [
      makeFeature({
        properties: { a: '1', b: '2', c: '3' },
        visibleFields: ['c', 'a'],
      }),
    ];
    render(<FeaturePopup longitude={0} latitude={0} features={features} onClose={vi.fn()} />);
    const cells = screen.getAllByRole('cell');
    // Row 0: c key + value, Row 1: a key + value
    expect(cells[0]).toHaveTextContent('C');
    expect(cells[1]).toHaveTextContent('3');
    expect(cells[2]).toHaveTextContent('A');
    expect(cells[3]).toHaveTextContent('1');
  });

  it('renders an object-valued property as its JSON text, not [object Object]', () => {
    const features: FeatureInfo[] = [
      makeFeature({
        properties: { metadata: { source: 'survey', accuracy: 5 } },
        visibleFields: ['metadata'],
      }),
    ];
    render(<FeaturePopup longitude={0} latitude={0} features={features} onClose={vi.fn()} />);
    expect(screen.getByText('{"source":"survey","accuracy":5}')).toBeInTheDocument();
    expect(screen.queryByText('[object Object]')).not.toBeInTheDocument();
  });

  it('clamps activeIndex when features.length shrinks below the active page', () => {
    const features: FeatureInfo[] = [
      makeFeature({ properties: { name: 'A' } }),
      makeFeature({ properties: { name: 'B' } }),
      makeFeature({ properties: { name: 'C' } }),
    ];
    const { rerender } = render(
      <FeaturePopup longitude={0} latitude={0} features={features} onClose={vi.fn()} />,
    );
    // Initial: page 1/3, showing A
    expect(screen.getByText('A')).toBeInTheDocument();

    // Shrink to a single feature — activeIndex would be out of bounds (0 is fine
    // here, but the effect should reset it whenever features.length < activeIndex).
    rerender(
      <FeaturePopup
        longitude={0}
        latitude={0}
        features={[makeFeature({ properties: { name: 'X' } })]}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByText('X')).toBeInTheDocument();
    // Pager hidden when only one feature
    expect(screen.queryByLabelText(/next feature/i)).not.toBeInTheDocument();
  });
});

describe('FeaturePopup Escape', () => {
  it('ignores an Escape another handler already consumed', () => {
    const onClose = vi.fn();
    render(<FeaturePopup longitude={0} latitude={0} features={[makeFeature()]} onClose={onClose} />);

    const handled = new KeyboardEvent('keydown', { key: 'Escape', cancelable: true, bubbles: true });
    handled.preventDefault();
    document.dispatchEvent(handled);
    expect(onClose).not.toHaveBeenCalled();

    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', cancelable: true, bubbles: true }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('leaves Escape alone while the popup sits inside an inert subtree', () => {
    const onClose = vi.fn();
    render(
      <div inert>
        <FeaturePopup longitude={0} latitude={0} features={[makeFeature()]} onClose={onClose} />
      </div>,
    );

    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', cancelable: true, bubbles: true }));
    expect(onClose).not.toHaveBeenCalled();
  });
});

// ---------------------------------------------------------------------------
// Row labels from attribute metadata
// ---------------------------------------------------------------------------

const mockUseAttributes = vi.fn((_datasetId?: string): { data?: unknown } => ({
  data: undefined,
}));
const mockUseDatasetRows = vi.fn((..._args: unknown[]): { data?: unknown; isError?: boolean; error?: unknown; isPlaceholderData?: boolean } => ({
  data: undefined,
}));
vi.mock('@/components/dataset/hooks/use-dataset', () => ({
  useAttributes: (datasetId?: string) => mockUseAttributes(datasetId),
  useDatasetRows: (...args: unknown[]) => mockUseDatasetRows(...args),
}));

function attribute(field_name: string, title: string | null, is_current = true) {
  return { id: field_name, dataset_id: 'ds-1', field_name, title, is_current };
}

describe('FeaturePopup — attribute titles', () => {
  it('labels a row with the attribute title and humanizes the rest', () => {
    mockUseAttributes.mockReturnValue({
      data: {
        attributes: [
          attribute('pop_2020', 'Population (2020 census)'),
          attribute('state', null),
        ],
        total: 2,
      },
    });
    render(
      <FeaturePopup
        longitude={0}
        latitude={0}
        features={[
          makeFeature({
            datasetId: 'ds-1',
            properties: { pop_2020: 5, state: 'NY' },
            visibleFields: ['pop_2020', 'state'],
          }),
        ]}
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByText('Population (2020 census)')).toBeInTheDocument();
    expect(screen.getByText('State')).toBeInTheDocument();
    expect(mockUseAttributes).toHaveBeenCalledWith('ds-1');
  });

  it('ignores the title of a column that is no longer current', () => {
    mockUseAttributes.mockReturnValue({
      data: { attributes: [attribute('pop_2020', 'Old label', false)], total: 1 },
    });
    render(
      <FeaturePopup
        longitude={0}
        latitude={0}
        features={[
          makeFeature({
            datasetId: 'ds-1',
            properties: { pop_2020: 5 },
            visibleFields: ['pop_2020'],
          }),
        ]}
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByText('Pop 2020')).toBeInTheDocument();
  });

  it('falls back to the title in column_info when the attributes call returns nothing', () => {
    mockUseAttributes.mockReturnValue({ data: undefined });
    render(
      <FeaturePopup
        longitude={0}
        latitude={0}
        features={[
          makeFeature({
            datasetId: 'ds-1',
            columnInfo: [
              { name: 'pop_2020', type: 'integer', title: 'Population (2020 census)' },
              { name: 'state', type: 'text' },
            ],
            properties: { pop_2020: 5, state: 'NY' },
            visibleFields: ['pop_2020', 'state'],
          }),
        ]}
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByText('Population (2020 census)')).toBeInTheDocument();
    expect(screen.getByText('State')).toBeInTheDocument();
  });

  it('prefers the live attribute title over the one in column_info', () => {
    mockUseAttributes.mockReturnValue({
      data: { attributes: [attribute('pop_2020', 'Current label')], total: 1 },
    });
    render(
      <FeaturePopup
        longitude={0}
        latitude={0}
        features={[
          makeFeature({
            datasetId: 'ds-1',
            columnInfo: [{ name: 'pop_2020', type: 'integer', title: 'Stale label' }],
            properties: { pop_2020: 5 },
            visibleFields: ['pop_2020'],
          }),
        ]}
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByText('Current label')).toBeInTheDocument();
  });
});

describe('FeaturePopup — coded values', () => {
  const labelled = {
    id: 'status',
    dataset_id: 'ds-1',
    field_name: 'status',
    title: 'Status',
    is_current: true,
    value_labels: { '1': 'Active', '2': 'Retired' },
  };

  function renderStatus(status: unknown, attributes: unknown[] = [labelled]) {
    mockUseAttributes.mockReturnValue({ data: { attributes, total: attributes.length } });
    render(
      <FeaturePopup
        longitude={0}
        latitude={0}
        features={[
          makeFeature({
            datasetId: 'ds-1',
            properties: { status },
            visibleFields: ['status'],
          }),
        ]}
        onClose={vi.fn()}
      />,
    );
  }

  it('shows the label with the raw code kept in the row', () => {
    renderStatus(1);
    const row = screen.getByRole('button', { name: /Status/ });
    expect(row).toHaveTextContent('StatusActive (1)');
    expect(screen.getByText('(1)')).toHaveClass('group-focus-visible:opacity-100');
  });

  it('shows the raw value when the code has no label or the column has none', () => {
    renderStatus(3);
    expect(screen.getByRole('button', { name: /Status/ })).toHaveTextContent('Status3');
  });

  it('shows labels carried in column_info when the attributes call returns nothing', () => {
    mockUseAttributes.mockReturnValue({ data: undefined });
    render(
      <FeaturePopup
        longitude={0}
        latitude={0}
        features={[
          makeFeature({
            datasetId: 'ds-1',
            columnInfo: [
              { name: 'status', type: 'integer', value_labels: { '1': 'Active' } },
            ],
            properties: { status: 1 },
            visibleFields: ['status'],
          }),
        ]}
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByRole('button', { name: /Status/ })).toHaveTextContent('StatusActive (1)');
  });

  it('prefers the live attribute labels over the ones in column_info', () => {
    mockUseAttributes.mockReturnValue({
      data: { attributes: [{ ...labelled, value_labels: { '1': 'Live' } }], total: 1 },
    });
    render(
      <FeaturePopup
        longitude={0}
        latitude={0}
        features={[
          makeFeature({
            datasetId: 'ds-1',
            columnInfo: [
              { name: 'status', type: 'integer', value_labels: { '1': 'Stale' } },
            ],
            properties: { status: 1 },
            visibleFields: ['status'],
          }),
        ]}
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByText('Live', { exact: false })).toBeInTheDocument();
    expect(screen.queryByText('Stale', { exact: false })).not.toBeInTheDocument();
  });

  it('ignores labels on a column that is no longer current', () => {
    renderStatus(1, [{ ...labelled, is_current: false }]);
    expect(screen.queryByText('Active')).not.toBeInTheDocument();
  });
});

describe('FeaturePopup — digit grouping', () => {
  it('shows a year or an identifier without digit grouping', () => {
    mockUseAttributes.mockReturnValue({
      data: {
        attributes: [
          { ...attribute('year_built', null), semantic_role: 'temporal' },
          { ...attribute('parcel_no', null), semantic_role: 'identifier' },
          { ...attribute('floor_area', null), semantic_role: 'measure' },
        ],
        total: 3,
      },
    });
    render(
      <FeaturePopup
        longitude={0}
        latitude={0}
        features={[
          makeFeature({
            datasetId: 'ds-1',
            properties: { year_built: 1952, parcel_no: 30012, floor_area: 1952 },
            visibleFields: ['year_built', 'parcel_no', 'floor_area'],
          }),
        ]}
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByText('1952')).toBeInTheDocument();
    expect(screen.getByText('30012')).toBeInTheDocument();
    expect(screen.getByText('1,952')).toBeInTheDocument();
  });

  it('takes the role from column_info when the attributes are not readable', () => {
    mockUseAttributes.mockReturnValue({ data: undefined });
    render(
      <FeaturePopup
        longitude={0}
        latitude={0}
        features={[
          makeFeature({
            properties: { year_built: 1952 },
            columnInfo: [{ name: 'year_built', type: 'integer', semantic_role: 'temporal' }],
          }),
        ]}
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByText('1952')).toBeInTheDocument();
  });
});

describe('FeaturePopup — fields read from the rows endpoint', () => {
  const lean = (overrides: Partial<FeatureInfo> = {}) => makeFeature({
    properties: { city: 'NYC' },
    datasetId: 'ds-1',
    featureId: 7,
    fetchRow: true,
    ...overrides,
  });
  const show = (feature: FeatureInfo) =>
    render(<FeaturePopup longitude={0} latitude={0} features={[feature]} onClose={vi.fn()} />);

  beforeEach(() => {
    mockUseAttributes.mockReturnValue({ data: undefined });
    mockUseDatasetRows.mockReset();
    mockUseDatasetRows.mockReturnValue({ data: undefined });
  });

  it('opens with the tile fields and a loading line, then adds the fetched fields', () => {
    show(lean());
    expect(screen.getByText('NYC')).toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent('Loading more fields');

    mockUseDatasetRows.mockReturnValue({ data: { rows: [{ gid: 7, city: 'NYC', mayor: 'Adams' }] } });
    cleanup();
    show(lean());
    expect(screen.getByText('Mayor')).toBeInTheDocument();
    expect(screen.getByText('Adams')).toBeInTheDocument();
    expect(screen.queryByText('Gid')).not.toBeInTheDocument();
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
  });

  it('reads the row by gid, with the embed token', () => {
    show(lean({ embedToken: 'et-1' }));
    expect(mockUseDatasetRows).toHaveBeenCalledWith(
      'ds-1', 1, 0, undefined, undefined, undefined, 7, { embedToken: 'et-1' },
    );
  });

  it('keeps the tile fields and shows an error line when the fetch fails', () => {
    mockUseDatasetRows.mockReturnValue({ data: undefined, isError: true });
    show(lean());
    expect(screen.getByText('NYC')).toBeInTheDocument();
    expect(screen.getByRole('alert')).toHaveTextContent('Could not load the other fields');
  });

  it.each([401, 403, 404])('shows only the tile fields, with no line, when the server refuses with %i', (status) => {
    mockUseDatasetRows.mockReturnValue({ data: undefined, isError: true, error: new ApiError('no', status) });
    show(lean());
    expect(screen.getByText('NYC')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
  });

  it('keeps the error line for a server fault', () => {
    mockUseDatasetRows.mockReturnValue({ data: undefined, isError: true, error: new ApiError('boom', 503) });
    show(lean());
    expect(screen.getByRole('alert')).toBeInTheDocument();
  });

  it('says the feature is gone, not "zoom in", when the lookup finds no row', () => {
    mockUseDatasetRows.mockReturnValue({ data: { rows: [] } });
    show(lean({ properties: {}, columnInfo: [{ name: 'city', type: 'text' }], zoomAtClick: 4 }));
    expect(screen.getByText('This feature is no longer in the dataset.')).toBeInTheDocument();
    expect(screen.queryByText('No attributes at this zoom')).not.toBeInTheDocument();
  });

  it('does not show the previous feature row while the next one loads', () => {
    mockUseDatasetRows.mockReturnValue({ data: { rows: [{ city: 'LA', mayor: 'Bass' }] }, isPlaceholderData: true });
    show(lean());
    expect(screen.queryByText('Bass')).not.toBeInTheDocument();
    expect(screen.getByRole('status')).toBeInTheDocument();
  });

  it('does not say "no attributes" or "zoom in" while the row loads', () => {
    show(lean({ properties: {}, columnInfo: [{ name: 'city', type: 'text' }], zoomAtClick: 4 }));
    expect(screen.queryByText('No attributes at this zoom')).not.toBeInTheDocument();
    expect(screen.queryByText('No attributes')).not.toBeInTheDocument();
  });

  it('shows the tile fields and fetches nothing when no gid identifies the feature', () => {
    show(lean({ featureId: undefined, fetchRow: false }));
    expect(screen.getByText('NYC')).toBeInTheDocument();
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('fetches nothing for a popup whose fields the author chose', () => {
    show(lean({ fetchRow: false, visibleFields: ['city'] }));
    expect(mockUseDatasetRows).toHaveBeenCalledWith(
      '', 1, 0, undefined, undefined, undefined, 7, { embedToken: undefined },
    );
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
  });
});

describe('FeaturePopup focus restore', () => {
  it("returns focus to the canvas of the map that holds the popup, not the first map on the page", () => {
    const hiddenMap = document.createElement('div');
    hiddenMap.className = 'maplibregl-map';
    hiddenMap.innerHTML = '<canvas class="maplibregl-canvas" tabindex="0"></canvas>';
    const ownMap = document.createElement('div');
    ownMap.className = 'maplibregl-map';
    ownMap.innerHTML = '<canvas class="maplibregl-canvas" tabindex="0"></canvas>';
    document.body.append(hiddenMap, ownMap);

    const { unmount } = render(<FeaturePopup longitude={0} latitude={0} features={[makeFeature()]} onClose={vi.fn()} />, {
      container: ownMap.appendChild(document.createElement('div')),
    });
    unmount();
    expect(document.activeElement).toBe(ownMap.querySelector('canvas'));
    hiddenMap.remove();
    ownMap.remove();
  });

  it('moves focus to the map on screen when its own map left the page, skipping inert ones', () => {
    const standby = document.createElement('div');
    standby.className = 'maplibregl-map';
    standby.setAttribute('inert', '');
    standby.innerHTML = '<canvas class="maplibregl-canvas" tabindex="0"></canvas>';
    const shown = document.createElement('div');
    shown.className = 'maplibregl-map';
    shown.innerHTML = '<canvas class="maplibregl-canvas" tabindex="0"></canvas>';
    const ownMap = document.createElement('div');
    ownMap.className = 'maplibregl-map';
    document.body.append(standby, shown, ownMap);

    const { unmount } = render(<FeaturePopup longitude={0} latitude={0} features={[makeFeature()]} onClose={vi.fn()} />, {
      container: ownMap.appendChild(document.createElement('div')),
    });
    ownMap.remove();
    unmount();
    expect(document.activeElement).toBe(shown.querySelector('canvas'));
    standby.remove();
    shown.remove();
  });

  it('leaves focus on a control the reader moved to before the popup closed', () => {
    const ownMap = document.createElement('div');
    ownMap.className = 'maplibregl-map';
    ownMap.innerHTML = '<canvas class="maplibregl-canvas" tabindex="0"></canvas>';
    const elsewhere = document.createElement('button');
    document.body.append(ownMap, elsewhere);

    const { unmount } = render(<FeaturePopup longitude={0} latitude={0} features={[makeFeature()]} onClose={vi.fn()} />, {
      container: ownMap.appendChild(document.createElement('div')),
    });
    elsewhere.focus();
    unmount();
    expect(document.activeElement).toBe(elsewhere);
    ownMap.remove();
    elsewhere.remove();
  });
});


describe('FeaturePopup: click to load media from other sites', () => {
  const photo = 'https://cdn.example.org/x.jpg';
  const clip = 'https://cdn.example.org/x.mp4';

  function renderPopup(url: string) {
    return render(
      <FeaturePopup
        longitude={0}
        latitude={0}
        features={[makeFeature({ properties: { media: url }, visibleFields: ['media'] })]}
        onClose={vi.fn()}
      />,
    );
  }

  // The property row is also a button (copy on click); the ask control is the <button>.
  const askButtons = (name: RegExp) =>
    screen.queryAllByRole('button', { name }).filter((el) => el.tagName === 'BUTTON');
  const askButton = async (name: RegExp) => {
    await waitFor(() => expect(askButtons(name)).toHaveLength(1));
    return askButtons(name)[0];
  };

  // Loading the flags also asks, so wait for the setting to settle first;
  // otherwise a rule that should load media could pass unnoticed.
  async function expectAsk(name: RegExp) {
    await waitFor(() => expect(flags.getFeatureFlags).toHaveBeenCalled());
    await act(async () => {
      await flags.getFeatureFlags.mock.results.at(-1)?.value.catch(() => {});
    });
    await askButton(name);
    expect(document.querySelector('img')).toBeNull();
    expect(document.querySelector('video')).toBeNull();
  }

  it('always mode loads at once', async () => {
    setMode('always');
    renderPopup(photo);
    await waitFor(() => expect(document.querySelector('img')).not.toBeNull());
    expect(askButtons(/load image/i)).toHaveLength(0);
  });

  it('ask mode names the host and loads one item on click', async () => {
    setMode('ask');
    useAuthStore.setState({ token: 'jwt' });
    renderPopup(photo);
    await expectAsk(/load image from cdn\.example\.org/i);
    await userEvent.click(await askButton(/load image from cdn\.example\.org/i));
    expect(document.querySelector('img')).toHaveAttribute('src', photo);
    expect(document.querySelector('img')).toHaveAttribute('referrerpolicy', 'no-referrer');
  });

  it.each(['ask', 'always'])('%s mode offers no button or player for a video on another host', async (mode) => {
    setMode(mode);
    renderPopup(clip);
    await waitFor(() => expect(screen.getByRole('link', { name: clip })).toBeInTheDocument());
    expect(askButtons(/load/i)).toHaveLength(0);
    expect(document.querySelector('video')).toBeNull();
  });

  it('a click does not carry over to a new popup', async () => {
    setMode('ask');
    const first = renderPopup(photo);
    await userEvent.click(await askButton(/load image/i));
    first.unmount();
    renderPopup(photo);
    await expectAsk(/load image from cdn\.example\.org/i);
  });

  it('a click allows only its own URL, so Next asks again for another host', async () => {
    setMode('ask');
    render(
      <FeaturePopup
        longitude={0}
        latitude={0}
        features={[
          makeFeature({ properties: { media: photo }, visibleFields: ['media'] }),
          makeFeature({ properties: { media: 'https://other.example.net/y.jpg' }, visibleFields: ['media'] }),
        ]}
        onClose={vi.fn()}
      />,
    );
    await userEvent.click(await askButton(/load image from cdn\.example\.org/i));
    expect(document.querySelector('img')).toHaveAttribute('src', photo);
    await userEvent.click(screen.getByRole('button', { name: /next/i }));
    await expectAsk(/load image from other\.example\.net/i);
  });

  it('asks again when a refresh of the setting fails after it read always', async () => {
    setMode('always');
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <FeaturePopup
          longitude={0}
          latitude={0}
          features={[makeFeature({ properties: { media: photo }, visibleFields: ['media'] })]}
          onClose={vi.fn()}
        />
      </QueryClientProvider>,
    );
    await waitFor(() => expect(document.querySelector('img')).not.toBeNull());
    setMode('fail');
    await act(async () => {
      await client.refetchQueries();
    });
    await askButton(/load image from cdn\.example\.org/i);
    expect(document.querySelector('img')).toBeNull();
  });

  it('auto mode asks signed-out viewers', async () => {
    setMode('auto');
    renderPopup(photo);
    await expectAsk(/load image from/i);
  });

  it('auto mode loads at once for a signed-in person in the app', async () => {
    setMode('auto');
    useAuthStore.setState({ token: 'jwt' });
    renderPopup(photo);
    await waitFor(() => expect(document.querySelector('img')).not.toBeNull());
  });

  it('auto mode asks a signed-in person on a public share link', async () => {
    setMode('auto');
    useAuthStore.setState({ token: 'jwt' });
    window.history.pushState({}, '', '/m/abc123');
    renderPopup(photo);
    await expectAsk(/load image from/i);
  });

  it('auto mode asks a signed-in person in an embed', async () => {
    setMode('auto');
    useAuthStore.setState({ token: 'jwt' });
    window.history.pushState({}, '', '/stories/s1/embed');
    renderPopup(photo);
    await expectAsk(/load image from/i);
  });

  it('asks when the setting cannot be read', async () => {
    setMode('fail');
    useAuthStore.setState({ token: 'jwt' });
    renderPopup(photo);
    await expectAsk(/load image from/i);
  });

  it('asks when the setting holds an unknown value', async () => {
    setMode('sometimes');
    useAuthStore.setState({ token: 'jwt' });
    renderPopup(photo);
    await expectAsk(/load image from/i);
  });

  it('loads media from the site\'s own origin without asking, even in ask mode', async () => {
    setMode('ask');
    renderPopup(`${window.location.origin}/media/x.jpg`);
    await waitFor(() => expect(document.querySelector('img')).not.toBeNull());
    expect(askButtons(/load image/i)).toHaveLength(0);
  });

  it('asks for a same-origin API path, which can redirect to another host', async () => {
    setMode('ask');
    renderPopup(`${window.location.origin}/api/datasets/x/download/cog?x=.png`);
    await expectAsk(/load image from/i);
    cleanup();
    renderPopup(`${window.location.origin}/%61pi/datasets/x/download/cog?x=.png`);
    await expectAsk(/load image from/i);
    cleanup();
    renderPopup(`${window.location.origin}//api/datasets/x/download/cog?x=.png`);
    await expectAsk(/load image from/i);
    cleanup();
    renderPopup(`${window.location.origin}/./api/datasets/x/download/cog?x=.png`);
    await expectAsk(/load image from/i);
    cleanup();
    renderPopup(`${window.location.origin}/x/../api/datasets/x/download/cog?x=.png`);
    await expectAsk(/load image from/i);
    cleanup();
    renderPopup(`${window.location.origin}/%2Fapi/datasets/x/download/cog?x=.png`);
    await expectAsk(/load image from/i);
    cleanup();
    renderPopup(`${window.location.origin}/%2fapi/datasets/x/download/cog?x=.png`);
    await expectAsk(/load image from/i);
    cleanup();
    renderPopup(`${window.location.origin}/x%2F..%2Fapi/datasets/x/download/cog?x=.png`);
    await expectAsk(/load image from/i);
    cleanup();
    renderPopup(`${window.location.origin}/API/datasets/x/download/cog?x=.png`);
    await expectAsk(/load image from/i);
  });

  it('shows the whole host on the button so a long name cannot hide its domain', async () => {
    setMode('ask');
    const host = `cdn.trusted.example.org.${'a'.repeat(60)}.evil.example`;
    renderPopup(`https://${host}/x.jpg`);
    const button = await askButton(/load image from/i);
    expect(button).toHaveTextContent(`Load image from ${host}`);
    expect(button.className).toContain('whitespace-normal');
    expect(button.className).toContain('break-all');
  });

  it('moves focus to the link after loading', async () => {
    setMode('ask');
    renderPopup(photo);
    await userEvent.click(await askButton(/load image/i));
    expect(screen.getByRole('link', { name: photo })).toHaveFocus();
  });

  it('activating the button does not copy the row value', async () => {
    setMode('ask');
    const writeText = vi.spyOn(navigator.clipboard, 'writeText');
    renderPopup(photo);
    await userEvent.click(await askButton(/load image/i));
    expect(writeText).not.toHaveBeenCalled();
    cleanup();
    renderPopup(photo);
    const button = await askButton(/load image/i);
    button.focus();
    await userEvent.keyboard('{Enter}');
    expect(writeText).not.toHaveBeenCalled();
    expect(document.querySelector('img')).not.toBeNull();
  });
});

describe('FeaturePopup — timestamp columns', () => {
  const MS = 1_700_000_000_000;
  const stamp = (ms: number) =>
    new Intl.DateTimeFormat('en', { dateStyle: 'medium', timeStyle: 'long' }).format(ms);
  const attribute = (field: string, units: string | null) => ({
    id: field,
    dataset_id: 'ds-1',
    field_name: field,
    data_type: 'bigint',
    semantic_role: 'temporal',
    units,
    is_current: true,
  });

  function renderQuake(attributes: unknown[], title: string | null = null) {
    mockUseAttributes.mockReturnValue({ data: { attributes, total: attributes.length } });
    render(
      <FeaturePopup
        longitude={0}
        latitude={0}
        features={[
          makeFeature({
            datasetId: 'ds-1',
            properties: { time: MS, updated: MS },
            visibleFields: ['time', 'updated'],
            title,
            titleExpression: title,
          }),
        ]}
        onClose={vi.fn()}
      />,
    );
  }

  it('shows a marked column as a date and leaves an unmarked integer alone', () => {
    renderQuake([attribute('time', 'epoch_milliseconds'), attribute('updated', null)]);
    expect(screen.getByRole('button', { name: /Time/ })).toHaveTextContent(stamp(MS));
    expect(screen.getByRole('button', { name: /Updated/ })).toHaveTextContent(String(MS));
  });

  it('reads the mark from column_info when the attributes are not readable', () => {
    mockUseAttributes.mockReturnValue({ data: undefined });
    render(
      <FeaturePopup
        longitude={0}
        latitude={0}
        features={[
          makeFeature({
            datasetId: 'ds-1',
            columnInfo: [{ name: 'time', type: 'bigint', semantic_role: 'temporal', units: 'epoch_milliseconds' }],
            properties: { time: MS },
            visibleFields: ['time'],
          }),
        ]}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByRole('button', { name: /Time/ })).toHaveTextContent(stamp(MS));
  });

  it('reads seconds and milliseconds differently', () => {
    renderQuake([attribute('time', 'epoch_seconds'), attribute('updated', null)]);
    expect(screen.getByRole('button', { name: /Time/ })).not.toHaveTextContent(stamp(MS));
  });

  it('formats the same value the same way in the title', () => {
    renderQuake([attribute('time', 'epoch_milliseconds'), attribute('updated', null)], 'M 5 at {time} ({updated})');
    expect(screen.getByText(`M 5 at ${stamp(MS)} (${MS})`)).toBeInTheDocument();
  });
});
