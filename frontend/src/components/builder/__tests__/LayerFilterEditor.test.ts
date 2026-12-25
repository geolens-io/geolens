import { createElement, useState } from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, fireEvent, render, screen, within } from '@/test/test-utils';
import { LayerFilterEditor, parseFilterExpression, buildFilterExpression } from '../LayerFilterEditor';
import { sanitizeNullableNumericFilter } from '@/lib/maplibre-filter-utils';
import type { FilterSpecification } from 'maplibre-gl';

// Column info used for buildFilterExpression tests
const columns = [
  { name: 'name', type: 'text' },
  { name: 'population', type: 'integer' },
  { name: 'active', type: 'boolean' },
];

// ---------------------------------------------------------------------------
// parseFilterExpression — discriminated result
// ---------------------------------------------------------------------------
describe('parseFilterExpression', () => {
  it('returns editable with empty conditions for null input', () => {
    const result = parseFilterExpression(null);
    expect(result.kind).toBe('editable');
    if (result.kind === 'editable') {
      expect(result.combinator).toBe('all');
      expect(result.conditions).toHaveLength(0);
    }
  });

  it('returns editable with empty conditions for undefined input', () => {
    const result = parseFilterExpression(undefined as unknown as FilterSpecification);
    expect(result.kind).toBe('editable');
    if (result.kind === 'editable') {
      expect(result.combinator).toBe('all');
      expect(result.conditions).toHaveLength(0);
    }
  });

  it('parses a simple bare expression as editable with "all" combinator', () => {
    const expr: FilterSpecification = ['==', ['get', 'name'], 'foo'] as FilterSpecification;
    const result = parseFilterExpression(expr);
    expect(result.kind).toBe('editable');
    if (result.kind === 'editable') {
      expect(result.combinator).toBe('all');
      expect(result.conditions).toHaveLength(1);
      expect(result.conditions[0].field).toBe('name');
      expect(result.conditions[0].operator).toBe('==');
      expect(result.conditions[0].value).toBe('foo');
    }
  });

  it('parses ["all", ...conditions] as editable with "all" combinator', () => {
    const expr: FilterSpecification = [
      'all',
      ['==', ['get', 'name'], 'bar'],
      ['>', ['get', 'population'], 1000],
    ] as FilterSpecification;
    const result = parseFilterExpression(expr);
    expect(result.kind).toBe('editable');
    if (result.kind === 'editable') {
      expect(result.combinator).toBe('all');
      expect(result.conditions).toHaveLength(2);
    }
  });

  it('parses ["any", ...conditions] as editable with "any" combinator', () => {
    const expr: FilterSpecification = [
      'any',
      ['==', ['get', 'name'], 'baz'],
      ['<', ['get', 'population'], 500],
    ] as FilterSpecification;
    const result = parseFilterExpression(expr);
    expect(result.kind).toBe('editable');
    if (result.kind === 'editable') {
      expect(result.combinator).toBe('any');
      expect(result.conditions).toHaveLength(2);
    }
  });

  it('parses a top-level is_null pattern as one editable condition', () => {
    const expr: FilterSpecification = [
      'any',
      ['!', ['has', 'name']],
      ['==', ['get', 'name'], null],
    ] as FilterSpecification;

    const result = parseFilterExpression(expr);

    expect(result.kind).toBe('editable');
    if (result.kind === 'editable') {
      expect(result.combinator).toBe('all');
      expect(result.conditions).toHaveLength(1);
      expect(result.conditions[0]).toMatchObject({
        field: 'name',
        operator: 'is_null',
        value: '',
      });
    }
  });

  it('returns opaque when a single sub-expression cannot be parsed inside "all"', () => {
    const expr: FilterSpecification = [
      'all',
      ['==', ['get', 'name'], 'foo'],
      ['case', ['==', ['get', 'x'], 1], true, false],
    ] as FilterSpecification;
    const result = parseFilterExpression(expr);
    expect(result.kind).toBe('opaque');
    if (result.kind === 'opaque') {
      expect(result.raw).toEqual(expr);
    }
  });

  it('returns opaque for a completely unknown top-level expression', () => {
    const expr: FilterSpecification = ['case', ['==', ['get', 'x'], 1], true, false] as FilterSpecification;
    const result = parseFilterExpression(expr);
    expect(result.kind).toBe('opaque');
    if (result.kind === 'opaque') {
      expect(result.raw).toEqual(expr);
    }
  });

  it('preserves the exact opaque raw value without modification', () => {
    // Use an expression with a sub-expression the parser cannot handle:
    // ['step', ...] is not parseable because e[1] is not ['get', field]
    const complexExpr: FilterSpecification = [
      'all',
      ['has', 'name'],
      ['step', ['zoom'], false, 10, true],
    ] as FilterSpecification;
    const result = parseFilterExpression(complexExpr);
    expect(result.kind).toBe('opaque');
    if (result.kind === 'opaque') {
      expect(result.raw).toBe(complexExpr); // same reference
    }
  });
});

// ---------------------------------------------------------------------------
// buildFilterExpression — combinator support
// ---------------------------------------------------------------------------
describe('buildFilterExpression', () => {
  it('writes a timestamp with time zone value as the UTC text tiles carry', () => {
    const tzColumns = [{ name: 'seen', type: 'timestamp with time zone' }];
    expect(
      buildFilterExpression(
        [
          { id: '1', field: 'seen', operator: '==', value: '2024-11-03 01:15:00-05' },
          { id: '2', field: 'seen', operator: 'in_list', value: '2024-11-03 05:30, soon' },
        ],
        tzColumns,
      ),
    ).toEqual([
      'all',
      ['==', ['get', 'seen'], '2024-11-03T06:15:00+00:00'],
      ['in', ['get', 'seen'], ['literal', ['2024-11-03T05:30:00+00:00', 'soon']]],
    ]);
  });

  it('returns null for empty conditions', () => {
    expect(buildFilterExpression([], columns)).toBeNull();
  });

  it('returns bare expression for single condition with "all" combinator', () => {
    const conditions = [{ id: '1', field: 'name', operator: '==', value: 'hello' }];
    const result = buildFilterExpression(conditions, columns, 'all');
    expect(result).toEqual(['all', ['==', ['get', 'name'], 'hello']]);
  });

  it('returns ["all", ...] for multiple conditions with "all" combinator', () => {
    const conditions = [
      { id: '1', field: 'name', operator: '==', value: 'hello' },
      { id: '2', field: 'population', operator: '>', value: '100' },
    ];
    const result = buildFilterExpression(conditions, columns, 'all');
    expect(Array.isArray(result)).toBe(true);
    expect((result as unknown[])[0]).toBe('all');
    expect((result as unknown[]).length).toBe(3);
  });

  it('guards numeric comparisons with a type check so null values never match', () => {
    const conditions = [{ id: '1', field: 'population', operator: '>', value: '100' }];
    const result = buildFilterExpression(conditions, columns, 'all');
    expect(result).toEqual([
      'all',
      ['all', ['!=', ['typeof', ['get', 'population']], 'null'], ['>', ['to-number', ['get', 'population'], -1_000_000_000_000], 100]],
    ]);
  });

  it('parses nullable-safe numeric comparisons back into editable conditions', () => {
    const expr: FilterSpecification = [
      'all',
      ['all', ['!=', ['typeof', ['get', 'population']], 'null'], ['<=', ['to-number', ['get', 'population'], 1_000_000_000_000], 500]],
    ] as FilterSpecification;
    const result = parseFilterExpression(expr);
    expect(result.kind).toBe('editable');
    if (result.kind === 'editable') {
      expect(result.conditions[0]).toMatchObject({
        field: 'population',
        operator: '<=',
        value: '500',
      });
    }
  });

  it('returns ["any", ...] for multiple conditions with "any" combinator', () => {
    const conditions = [
      { id: '1', field: 'name', operator: '==', value: 'hello' },
      { id: '2', field: 'population', operator: '<', value: '50' },
    ];
    const result = buildFilterExpression(conditions, columns, 'any');
    expect(Array.isArray(result)).toBe(true);
    expect((result as unknown[])[0]).toBe('any');
    expect((result as unknown[]).length).toBe(3);
  });

  it('defaults to "all" combinator when no combinator argument given', () => {
    const conditions = [
      { id: '1', field: 'name', operator: '==', value: 'a' },
      { id: '2', field: 'name', operator: '==', value: 'b' },
    ];
    const result = buildFilterExpression(conditions, columns);
    expect((result as unknown[])[0]).toBe('all');
  });

  it('returns bare expression for single condition with "any" combinator (no wrapping needed)', () => {
    const conditions = [{ id: '1', field: 'name', operator: '==', value: 'solo' }];
    const result = buildFilterExpression(conditions, columns, 'any');
    // Single condition — always wrapped in combinator
    expect(result).toEqual(['any', ['==', ['get', 'name'], 'solo']]);
  });
});

// ---------------------------------------------------------------------------
// Raw JSON validation helpers (inline logic tests)
// ---------------------------------------------------------------------------
describe('raw JSON parsing', () => {
  it('successfully parses a valid filter expression string', () => {
    const raw = JSON.stringify(['==', ['get', 'name'], 'foo']);
    expect(() => JSON.parse(raw)).not.toThrow();
    const parsed = JSON.parse(raw);
    expect(parsed[0]).toBe('==');
  });

  it('throws on invalid JSON', () => {
    const invalid = '{ not valid json ';
    expect(() => JSON.parse(invalid)).toThrow();
  });

  it('invalid JSON parse returns descriptive error', () => {
    const invalid = '["==", ["get", "name"],]';
    let errorMsg = '';
    try {
      JSON.parse(invalid);
    } catch (e) {
      errorMsg = (e as Error).message;
    }
    expect(errorMsg).not.toBe('');
  });
});

// ---------------------------------------------------------------------------
// Roundtrip: opaque expression preserved through raw JSON cycle
// ---------------------------------------------------------------------------
describe('opaque roundtrip', () => {
  it('opaque expression roundtrips through JSON.stringify/parse without modification', () => {
    const originalExpr: FilterSpecification = [
      'all',
      ['has', 'name'],
      ['step', ['zoom'], false, 10, true],
    ] as FilterSpecification;

    const parseResult = parseFilterExpression(originalExpr);
    expect(parseResult.kind).toBe('opaque');

    if (parseResult.kind === 'opaque') {
      const serialized = JSON.stringify(parseResult.raw);
      const deserialized = JSON.parse(serialized) as FilterSpecification;
      // After roundtrip, re-parsing should still be opaque
      const reparse = parseFilterExpression(deserialized);
      expect(reparse.kind).toBe('opaque');
    }
  });
});

describe('LayerFilterEditor layout', () => {
  it('labels filters as selected-layer scoped', () => {
    render(createElement(LayerFilterEditor, {
      columnInfo: columns,
      filter: null,
      layerName: 'Road segments',
      onFilterChange: vi.fn(),
    }));

    expect(screen.getByText('Layer filter')).toBeInTheDocument();
    expect(screen.getByText(/Applies only to Road segments/i)).toBeInTheDocument();
  });

  it('keeps the field selector on its own row before operator and value controls', () => {
    render(createElement(LayerFilterEditor, {
      columnInfo: [
        { name: 'very_long_descriptive_field_name', type: 'text' },
        ...columns,
      ],
      filter: ['all', ['==', ['get', 'very_long_descriptive_field_name'], 'Parks']] as FilterSpecification,
      onFilterChange: vi.fn(),
    }));

    const condition = screen.getByTestId('filter-condition-row');
    const fieldRow = within(condition).getByTestId('filter-field-row');
    const valueRow = within(condition).getByTestId('filter-value-row');

    expect(fieldRow).toContainElement(screen.getByRole('combobox', { name: 'Field' }));
    expect(valueRow).toContainElement(screen.getByRole('combobox', { name: 'Op' }));
    expect(valueRow).toContainElement(screen.getByRole('textbox', { name: 'Value' }));
    expect(valueRow).toContainElement(screen.getByRole('button', { name: 'Remove condition' }));
    expect(fieldRow).not.toBe(valueRow);
  });

  it('adds a boolean equality condition with an emitted true value', () => {
    const onFilterChange = vi.fn();
    render(createElement(LayerFilterEditor, {
      columnInfo: [{ name: 'active', type: 'boolean' }],
      filter: null,
      onFilterChange,
    }));

    fireEvent.click(screen.getByRole('button', { name: /add filter/i }));

    expect(onFilterChange).toHaveBeenCalledWith(['all', ['==', ['get', 'active'], true]]);
  });
});

// ---------------------------------------------------------------------------
// Value input debounce at 200ms
// ---------------------------------------------------------------------------
describe('LayerFilterEditor - value input debounce', () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  function renderTextFilter() {
    const onFilterChange = vi.fn();
    const { unmount } = render(createElement(LayerFilterEditor, {
      columnInfo: columns,
      filter: ['all', ['==', ['get', 'name'], 'foo']] as FilterSpecification,
      onFilterChange,
    }));
    const input = screen.getByRole('textbox', { name: 'Value' });
    const change = (value: string) => fireEvent.change(input, { target: { value } });
    return { change, onFilterChange, unmount };
  }

  it('emits only the final expression 200ms after the last keystroke', () => {
    const { change, onFilterChange } = renderTextFilter();
    change('a');
    act(() => { vi.advanceTimersByTime(50); });
    change('ab');
    act(() => { vi.advanceTimersByTime(50); });
    change('abc');
    act(() => { vi.advanceTimersByTime(199); });
    expect(onFilterChange).not.toHaveBeenCalled();

    act(() => { vi.advanceTimersByTime(1); });
    expect(onFilterChange).toHaveBeenCalledExactlyOnceWith(['all', ['==', ['get', 'name'], 'abc']]);
  });

  it('cancels the pending expression on unmount', () => {
    const { change, onFilterChange, unmount } = renderTextFilter();
    change('bar');
    unmount();
    act(() => { vi.advanceTimersByTime(200); });
    expect(onFilterChange).not.toHaveBeenCalled();
  });

  it('applies an operator change immediately and cancels the pending expression', () => {
    const { change, onFilterChange } = renderTextFilter();
    change('bar');
    // Radix scrolls the selected option into view, which jsdom doesn't implement.
    const scrollIntoView = Element.prototype.scrollIntoView;
    try {
      Element.prototype.scrollIntoView = vi.fn();
      fireEvent.keyDown(screen.getByRole('combobox', { name: 'Op' }), { key: 'Enter' });
      fireEvent.click(screen.getByRole('option', { name: 'not equals' }));
    } finally {
      Element.prototype.scrollIntoView = scrollIntoView;
    }
    expect(onFilterChange).toHaveBeenCalledExactlyOnceWith(['all', ['!=', ['get', 'name'], 'bar']]);

    act(() => { vi.advanceTimersByTime(200); });
    expect(onFilterChange).toHaveBeenCalledTimes(1);
  });

  it('keeps a raw Apply when a value change was still waiting', () => {
    const onFilterChange = vi.fn();
    render(createElement(LayerFilterEditor, {
      columnInfo: columns,
      filter: ['all', ['==', ['get', 'name'], 'foo']] as FilterSpecification,
      onFilterChange,
    }));

    fireEvent.change(screen.getByRole('textbox', { name: 'Value' }), { target: { value: 'bar' } });
    fireEvent.click(screen.getByRole('button', { name: 'JSON' }));
    fireEvent.change(screen.getByRole('textbox', { name: 'JSON' }), {
      target: { value: '["==", ["get", "name"], "raw"]' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Apply' }));
    act(() => { vi.advanceTimersByTime(200); });

    expect(onFilterChange).toHaveBeenLastCalledWith(['==', ['get', 'name'], 'raw']);
  });

  it('reports each value change at once when `immediate`', () => {
    const onFilterChange = vi.fn();
    render(createElement(LayerFilterEditor, {
      columnInfo: columns,
      filter: ['all', ['==', ['get', 'name'], 'foo']] as FilterSpecification,
      onFilterChange,
      immediate: true,
    }));

    fireEvent.change(screen.getByRole('textbox', { name: 'Value' }), { target: { value: 'bar' } });

    expect(onFilterChange).toHaveBeenLastCalledWith(['all', ['==', ['get', 'name'], 'bar']]);
  });
});

// ---------------------------------------------------------------------------
// featureCount empty-state hint + Clear filter button
// ---------------------------------------------------------------------------
// ---------------------------------------------------------------------------
// Raw-apply empty-array ([]) must CLEAR (emit null), never persist []
// ---------------------------------------------------------------------------
describe('LayerFilterEditor - EDIT-03 raw-apply empty-array clear', () => {
  function enterRawModeAndApply(
    rawValue: string,
    onFilterChange: (expression: FilterSpecification | null) => void,
  ) {
    render(createElement(LayerFilterEditor, {
      columnInfo: columns,
      filter: null,
      onFilterChange,
    }));

    // Toggle into raw JSON mode (header button labelled "JSON")
    fireEvent.click(screen.getByRole('button', { name: 'JSON' }));

    const textarea = screen.getByRole('textbox');
    fireEvent.change(textarea, { target: { value: rawValue } });

    fireEvent.click(screen.getByRole('button', { name: 'Apply' }));
  }

  it('EDIT-03 — applying "[]" emits onFilterChange(null), never an empty array', () => {
    const onFilterChange = vi.fn();
    enterRawModeAndApply('[]', onFilterChange);

    expect(onFilterChange).toHaveBeenCalledTimes(1);
    const emitted = onFilterChange.mock.calls[0][0];
    expect(emitted).toBeNull();
    // Hard guard: must NOT have emitted an empty array
    expect(Array.isArray(emitted)).toBe(false);
  });

  it('EDIT-03 — applying "[]" does NOT show the "Invalid JSON" raw error', () => {
    const onFilterChange = vi.fn();
    enterRawModeAndApply('[]', onFilterChange);

    expect(screen.queryByText('Invalid JSON')).not.toBeInTheDocument();
  });

  it('EDIT-03 — a valid non-empty raw expression still applies and does NOT take the clear path', () => {
    const onFilterChange = vi.fn();
    enterRawModeAndApply('["==",["get","name"],"foo"]', onFilterChange);

    expect(onFilterChange).toHaveBeenCalledTimes(1);
    expect(onFilterChange).toHaveBeenCalledWith(['==', ['get', 'name'], 'foo']);
    expect(screen.queryByText('Invalid JSON')).not.toBeInTheDocument();
  });

  // The raw-mode <Textarea> had no accessible-name mechanism at
  // all -- it only renders once rawMode is toggled on, so the gating axe
  // suite structurally cannot reach it.
  it('#1778 — the raw JSON textarea has an accessible name', () => {
    render(createElement(LayerFilterEditor, {
      columnInfo: columns,
      filter: null,
      onFilterChange: vi.fn(),
    }));

    fireEvent.click(screen.getByRole('button', { name: 'JSON' }));

    expect(screen.getByRole('textbox')).toHaveAccessibleName();
  });
});

describe('LayerFilterEditor - EASY-18 empty-state hint', () => {
  it('EASY-18 — renders empty-state hint + Clear button when filter non-null AND featureCount=0', () => {
    const onFilterChange = vi.fn();
    render(createElement(LayerFilterEditor, {
      columnInfo: columns,
      filter: ['all', ['==', ['get', 'name'], 'x']] as FilterSpecification,
      onFilterChange,
      featureCount: 0,
    }));

    expect(screen.getByText('0 features in view — check your filter')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /clear filter/i })).toBeInTheDocument();
  });

  it('EASY-18 — does NOT render hint when filter is null', () => {
    const onFilterChange = vi.fn();
    render(createElement(LayerFilterEditor, {
      columnInfo: columns,
      filter: null,
      onFilterChange,
      featureCount: 0,
    }));

    expect(screen.queryByText('0 features in view — check your filter')).not.toBeInTheDocument();
  });

  it('EASY-18 — does NOT render hint when featureCount > 0', () => {
    const onFilterChange = vi.fn();
    render(createElement(LayerFilterEditor, {
      columnInfo: columns,
      filter: ['all', ['==', ['get', 'name'], 'x']] as FilterSpecification,
      onFilterChange,
      featureCount: 5,
    }));

    expect(screen.queryByText('0 features in view — check your filter')).not.toBeInTheDocument();
  });

  it('EASY-18 — does NOT render hint when featureCount is undefined / null', () => {
    const onFilterChange = vi.fn();
    render(createElement(LayerFilterEditor, {
      columnInfo: columns,
      filter: ['all', ['==', ['get', 'name'], 'x']] as FilterSpecification,
      onFilterChange,
      // featureCount deliberately omitted
    }));

    expect(screen.queryByText('0 features in view — check your filter')).not.toBeInTheDocument();
  });

  it('EASY-18 — Clear button invokes onFilterChange(null) (dispatcher boundary regression pin)', () => {
    const onFilterChange = vi.fn();
    render(createElement(LayerFilterEditor, {
      columnInfo: columns,
      filter: ['all', ['==', ['get', 'name'], 'x']] as FilterSpecification,
      onFilterChange,
      featureCount: 0,
    }));

    const clearBtn = screen.getByRole('button', { name: /clear filter/i });
    fireEvent.click(clearBtn);

    expect(onFilterChange).toHaveBeenCalledWith(null);
  });
});

// ---------------------------------------------------------------------------
// Multi-condition round-trip through the real emit -> sanitize
// -> feed-back loop (mirrors handleFilterChange in use-layer-map-sync.ts).
// ---------------------------------------------------------------------------
// A controlled wrapper that holds `filter` state and — exactly like the real
// parent — routes every emitted value through the real sanitizeNullableNumericFilter
// before feeding it back down as the `filter` prop.
function ControlledFilterHarness({
  columnInfo,
}: {
  columnInfo: { name: string; type: string }[];
}) {
  const [filter, setFilter] = useState<FilterSpecification | null>(null);
  return createElement(LayerFilterEditor, {
    columnInfo,
    filter,
    onFilterChange: (f: FilterSpecification | null) => {
      setFilter(sanitizeNullableNumericFilter(f));
    },
  });
}

describe('LayerFilterEditor - B-001 / FL-01: multi-condition round-trip', () => {
  // Numeric column first so addCondition() defaults the new row's field to it.
  const numericFirstColumns = [
    { name: 'population', type: 'integer' },
    { name: 'name', type: 'text' },
  ];

  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('a second condition row survives the emit -> sanitize -> feed-back -> debounce cycle', () => {
    render(createElement(ControlledFilterHarness, { columnInfo: numericFirstColumns }));

    // Add the first condition (defaults to the numeric "population" field).
    fireEvent.click(screen.getByRole('button', { name: /add filter/i }));

    let rows = screen.getAllByTestId('filter-condition-row');
    expect(rows).toHaveLength(1);

    // Give it a valid numeric value so it emits (debounced value-input path).
    const firstValueInput = within(rows[0]).getByRole('textbox', { name: 'Value' });
    act(() => {
      fireEvent.change(firstValueInput, { target: { value: '100' } });
    });
    act(() => {
      vi.advanceTimersByTime(200);
    });

    rows = screen.getAllByTestId('filter-condition-row');
    expect(rows).toHaveLength(1);
    expect((within(rows[0]).getByRole('textbox', { name: 'Value' }) as HTMLInputElement).value).toBe('100');

    // Add a second (empty) condition — this is the row that used to get wiped
    // by the spurious prop-driven re-parse once the emitted filter round-tripped
    // through sanitizeNullableNumericFilter.
    fireEvent.click(screen.getByRole('button', { name: /add filter/i }));

    rows = screen.getAllByTestId('filter-condition-row');
    expect(rows).toHaveLength(2);

    // The first condition's value must not have been reset/reminted by the
    // feed-back re-parse.
    expect((within(rows[0]).getByRole('textbox', { name: 'Value' }) as HTMLInputElement).value).toBe('100');
  });
});

// ---------------------------------------------------------------------------
// Numeric in_list per-entry NaN guard
// ---------------------------------------------------------------------------
describe('numeric in_list per-entry validation', () => {
  it('drops non-numeric entries instead of emitting a mixed-type literal', () => {
    const conditions = [{ id: '1', field: 'population', operator: 'in_list', value: '1,abc,3' }];
    const result = buildFilterExpression(conditions, columns, 'all');
    expect(result).toEqual(['all', ['in', ['get', 'population'], ['literal', [1, 3]]]]);
  });

  it('keeps a fully-numeric list valid (the whole-string NaN check rejected it)', () => {
    const conditions = [{ id: '1', field: 'population', operator: 'in_list', value: '10, 20' }];
    const result = buildFilterExpression(conditions, columns, 'all');
    expect(result).toEqual(['all', ['in', ['get', 'population'], ['literal', [10, 20]]]]);
  });

  it('drops the whole condition when no entry is numeric', () => {
    const conditions = [{ id: '1', field: 'population', operator: 'in_list', value: 'abc,def' }];
    expect(buildFilterExpression(conditions, columns, 'all')).toBeNull();
  });

  it('not_in_list applies the same per-entry guard', () => {
    const conditions = [{ id: '1', field: 'population', operator: 'not_in_list', value: '5,junk' }];
    const result = buildFilterExpression(conditions, columns, 'all');
    expect(result).toEqual(['all', ['!', ['in', ['get', 'population'], ['literal', [5]]]]]);
  });
});

// ---------------------------------------------------------------------------
// A pending debounced value emit must be cancelled by any
// immediate emit — otherwise the stale 200ms timer re-emits the pre-change
// filter, overwrites the newer one, and (because lastEmittedFilterRef is set
// to the stale value) the prop-sync effect never corrects the UI, so the
// wrong filter persists on Save.
// ---------------------------------------------------------------------------
describe('LayerFilterEditor - stale debounce cancellation (B-033)', () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('removing a condition inside the debounce window is not clobbered by the pending value emit', () => {
    const onFilterChange = vi.fn();
    const existingFilter: FilterSpecification = [
      'all',
      ['==', ['get', 'name'], 'foo'],
      ['==', ['get', 'name'], 'bar'],
    ] as FilterSpecification;

    render(createElement(LayerFilterEditor, {
      columnInfo: columns,
      filter: existingFilter,
      onFilterChange,
    }));

    // Type into the FIRST condition's value input — arms the 200ms timer with
    // a snapshot that still contains BOTH conditions. (fireEvent.change drives
    // the controlled input through React onChange; a raw 'input' event does
    // not update React state, which would leave the timer unarmed and the
    // race unexercised.)
    const valueInputs = screen.getAllByRole('textbox', { name: 'Value' });
    act(() => {
      fireEvent.change(valueInputs[0], { target: { value: 'typed' } });
    });

    // Remove the SECOND condition before the timer fires (immediate emit).
    const removeButtons = screen.getAllByRole('button', { name: 'Remove condition' });
    act(() => {
      fireEvent.click(removeButtons[1]);
    });

    // Let any stale timer fire. Before the fix, it re-emitted the 2-condition
    // snapshot, resurrecting the deleted condition as the LAST emitted filter.
    act(() => {
      vi.advanceTimersByTime(250);
    });

    const lastEmitted = onFilterChange.mock.calls.at(-1)?.[0] as unknown[];
    expect(lastEmitted).toEqual(['all', ['==', ['get', 'name'], 'typed']]);
  });
});

// ---------------------------------------------------------------------------
// Separators-only lists drop cleanly; boolean
// columns support != end-to-end.
// ---------------------------------------------------------------------------
describe('separator-only in_list and boolean != (B-054/F-05, F-06)', () => {
  it('drops an in_list of only separators instead of an always-false empty literal', () => {
    const conditions = [{ id: '1', field: 'name', operator: 'in_list', value: ',, ,' }];
    expect(buildFilterExpression(conditions, columns, 'all')).toBeNull();
  });

  it('emits != for boolean columns', () => {
    const conditions = [{ id: '1', field: 'active', operator: '!=', value: 'true' }];
    expect(buildFilterExpression(conditions, columns, 'all')).toEqual([
      'all',
      ['!=', ['get', 'active'], true],
    ]);
  });

  it('renders the true/false select (not a text input) for boolean != (codex P3 on #527)', () => {
    render(createElement(LayerFilterEditor, {
      columnInfo: [{ name: 'active', type: 'boolean' }],
      filter: ['all', ['!=', ['get', 'active'], true]] as FilterSpecification,
      onFilterChange: vi.fn(),
    }));

    const valueRow = screen.getByTestId('filter-value-row');
    expect(within(valueRow).queryByRole('textbox', { name: 'Value' })).toBeNull();
    expect(within(valueRow).getByRole('combobox', { name: 'Value' })).toBeInTheDocument();
  });
});

describe('a condition on a column the dataset no longer has', () => {
  const renderFilter = (field: unknown, columnInfo = columns) =>
    render(
      createElement(LayerFilterEditor, {
        columnInfo,
        filter: ['==', ['get', field], 5] as FilterSpecification,
        onFilterChange: vi.fn(),
        featureCount: 0,
      }),
    );

  it('names the column instead of pointing off-screen', () => {
    renderFilter('score');
    expect(screen.getByText(/Column "score" is no longer available/)).toBeInTheDocument();
    expect(screen.queryByText(/off-screen/)).not.toBeInTheDocument();
  });

  it.each([
    ['gid, which every tile carries', 'gid', columns],
    ['a dataset whose columns are unknown', 'score', []],
    ['a computed name', ['concat', 'a', 'b'], columns],
  ])('says nothing about %s', (_case, field, columnInfo) => {
    renderFilter(field, columnInfo);
    expect(screen.queryByText(/no longer available/)).not.toBeInTheDocument();
    expect(screen.getByText(/off-screen/)).toBeInTheDocument();
  });
});
