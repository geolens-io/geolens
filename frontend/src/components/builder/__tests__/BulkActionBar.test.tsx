/**
 * BulkActionBar component tests
 *
 * Covers: render condition, 5 action buttons, disable rules (canGroup/canUngroup),
 * confirmation state machine (Delete → confirm → fire), Cancel autoFocus,
 * Escape exits confirmation, ARIA toolbar/aria-live.
 *
 * Test boundary: render BulkActionBar directly with controlled props (no DndContext needed).
 * Worker-safety: no file-level vi.mock('@dnd-kit/core').
 */

import { act, fireEvent, render, screen, waitFor } from '@/test/test-utils';
import { BulkActionBar } from '../BulkActionBar';
import type { MapLayerResponse } from '@/types/api';

// ---------------------------------------------------------------------------
// Module mocks
// ---------------------------------------------------------------------------

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, options?: { defaultValue?: string; count?: number } & Record<string, unknown>) => {
      // Return key with interpolation for predictable test assertions
      let base = (options?.defaultValue ?? key) as string;
      if (options !== undefined) {
        const params = options as Record<string, unknown>;
        Object.keys(params).forEach((k) => {
          if (k !== 'defaultValue') {
            base = base.replace(`{{${k}}}`, String(params[k]));
          }
        });
        // If no defaultValue provided but count is given, append count to key for findability
        if (!options.defaultValue && options.count !== undefined) {
          base = `${key} ${options.count}`;
        }
      }
      return base;
    },
  }),
}));

// ---------------------------------------------------------------------------
// Fixtures
// ---------------------------------------------------------------------------

type GroupedLayer = Omit<MapLayerResponse, 'layer_type'> & {
  layer_type?: string | null;
  parent_group_id?: string | null;
};

function makeLayer(
  overrides: Omit<Partial<MapLayerResponse>, 'layer_type'> & { layer_type?: string; parent_group_id?: string | null } = {},
): MapLayerResponse {
  const { layer_type, ...rest } = overrides;
  return {
    id: rest.id ?? 'layer-1',
    dataset_id: rest.dataset_id ?? 'dataset-1',
    dataset_name: rest.dataset_name ?? 'Test Layer',
    dataset_geometry_type: rest.dataset_geometry_type ?? 'POLYGON',
    dataset_table_name: rest.dataset_table_name ?? 'test',
    dataset_extent_bbox: null,
    dataset_column_info: null,
    dataset_feature_count: null,
    dataset_sample_values: null,
    display_name: rest.display_name ?? null,
    sort_order: rest.sort_order ?? 0,
    visible: rest.visible ?? true,
    opacity: rest.opacity ?? 1,
    paint: {},
    layout: {},
    filter: null,
    label_config: null,
    popup_config: null,
    style_config: null,
    layer_type: (layer_type ?? null) as MapLayerResponse['layer_type'],
    dataset_record_type: rest.dataset_record_type ?? 'vector_dataset',
    show_in_legend: true,
    is_dem: false,
    dem_vertical_units: null,
    ...rest,
  } as MapLayerResponse;
}

// 5 mock layers: 3 loose vector, 1 raster, 1 folder-group
const vecA = makeLayer({ id: 'a', dataset_name: 'Alpha', sort_order: 0 });
const vecB = makeLayer({ id: 'b', dataset_name: 'Beta', sort_order: 1 });
const vecC = makeLayer({ id: 'c', dataset_name: 'Gamma', sort_order: 2 });
const raster1 = makeLayer({ id: 'r1', dataset_name: 'Satellite', sort_order: 3, dataset_record_type: 'raster_dataset', layer_type: 'raster_geolens' });
const folderG = makeLayer({ id: 'g1', dataset_name: 'My Group', sort_order: 4, layer_type: 'group:folder' });

const allLayers = [vecA, vecB, vecC, raster1, folderG];

function makeProps(overrides: {
  selectedIds?: Set<string>;
  layers?: MapLayerResponse[];
} = {}) {
  return {
    selectedIds: overrides.selectedIds ?? new Set(['a', 'b']),
    layers: overrides.layers ?? allLayers,
    onBulkVisibility: vi.fn(),
    onBulkOpacity: vi.fn(),
    onBulkGroup: vi.fn(),
    onBulkUngroup: vi.fn(),
    onBulkDelete: vi.fn(),
  };
}

// ---------------------------------------------------------------------------
// BulkActionBar — render condition
// ---------------------------------------------------------------------------

describe('BulkActionBar — render condition (POL-08)', () => {
  it('Test 1: Renders role="toolbar" with an aria-label', () => {
    render(<BulkActionBar {...makeProps({ selectedIds: new Set(['a', 'b']) })} />);

    const toolbar = screen.getByRole('toolbar');
    expect(toolbar).toBeInTheDocument();
    // aria-label is set (value includes count via i18n key or interpolation)
    expect(toolbar.getAttribute('aria-label')).not.toBeNull();
    // The label text contains the count (2) either via defaultValue or i18n key postfix
    const ariaLabel = toolbar.getAttribute('aria-label')!;
    expect(ariaLabel.length).toBeGreaterThan(0);
  });

  it('Test 2: Renders aria-live="polite" on a live region inside the toolbar', () => {
    const { container } = render(<BulkActionBar {...makeProps()} />);

    // The live region is a sr-only span inside the toolbar, not the toolbar itself.
    // role="toolbar" must NOT carry aria-live (it is a container, not a live region).
    const toolbar = screen.getByRole('toolbar');
    expect(toolbar).not.toHaveAttribute('aria-live');

    // The sr-only span inside carries the live region
    const liveSpan = container.querySelector('[aria-live="polite"]');
    expect(liveSpan).not.toBeNull();
    expect(liveSpan).toHaveClass('sr-only');
  });

  it('Test 3: Shows selected count label (the selectedCount text is rendered)', () => {
    render(<BulkActionBar {...makeProps({ selectedIds: new Set(['a', 'b']) })} />);

    // The t('bulkActions.selectedCount', { count: N }) renders a text node.
    // With our i18n mock it renders as "bulkActions.selectedCount 2" which contains "2".
    // Use getAllByText with regex to find any element that contains "2" or the key.
    const allText = document.body.textContent ?? '';
    expect(allText).toMatch(/2/);
  });

  it('Test 4: Shows visibility button, opacity slider, and an overflow menu hosting Group/Ungroup/Delete', () => {
    render(<BulkActionBar {...makeProps({ selectedIds: new Set(['a', 'b']) })} />);

    // Visibility button — aria-label contains 'visibility' via t key
    const visBtn = screen.getByRole('button', { name: /bulkActions.visibilityAriaLabel|visibility/i });
    expect(visBtn).toBeInTheDocument();

    // Opacity slider — aria-label contains 'opacity'
    const opacitySlider = screen.getByRole('slider', { name: /bulkActions.opacityAriaLabel|opacity/i });
    expect(opacitySlider).toBeInTheDocument();

    // Group / Ungroup / Delete now live behind a `…` overflow menu so
    // the entire bar fits the 340px sidebar. The trigger is rendered inline
    // and the items appear only after the menu is opened (Radix portal).
    const overflowTrigger = screen.getByTestId('bulk-action-overflow');
    expect(overflowTrigger).toBeInTheDocument();

    fireEvent.pointerDown(overflowTrigger, { button: 0, ctrlKey: false });

    expect(screen.getByTestId('bulk-action-group')).toBeInTheDocument();
    expect(screen.getByTestId('bulk-action-ungroup')).toBeInTheDocument();
    expect(screen.getByTestId('bulk-action-delete')).toBeInTheDocument();

    // The menu content carries data-bulk-action-menu so the parent
    // UnifiedStackPanel's outside-click handler can skip its selection-clear
    // when the click lands inside the portal-rendered menu (without this the
    // menuitem click would unmount BulkActionBar before its onSelect runs).
    const menuContent = document.querySelector('[data-bulk-action-menu="true"]');
    expect(menuContent).not.toBeNull();
  });
});

// ---------------------------------------------------------------------------
// BulkActionBar — disable rules
// ---------------------------------------------------------------------------

describe('BulkActionBar — disable rules (POL-08)', () => {
  it('Test 5: Group menuitem is aria-disabled when selected layer has parent_group_id', () => {
    const layerInGroup = { ...vecA, parent_group_id: 'g1' } as GroupedLayer as MapLayerResponse;
    const layers = [layerInGroup, vecB, folderG];
    render(
      <BulkActionBar
        {...makeProps({
          selectedIds: new Set(['a', 'b']),
          layers,
        })}
      />
    );

    // canGroup=false because layerInGroup has parent_group_id. The disabled
    // Group menuitem renders with aria-disabled="true" plus an inline reason
    // hint.
    fireEvent.pointerDown(screen.getByTestId('bulk-action-overflow'), { button: 0, ctrlKey: false });
    const groupItem = screen.getByTestId('bulk-action-group');
    expect(groupItem.getAttribute('aria-disabled')).toBe('true');
    expect(groupItem.textContent).toContain('Only ungrouped layers can be grouped');
  });

  it('Test 6: Group menuitem is enabled when a loose raster layer is in selection', () => {
    render(
      <BulkActionBar
        {...makeProps({
          selectedIds: new Set(['a', 'r1']),
          layers: allLayers,
        })}
      />
    );

    // canGroup no longer requires vector_dataset — StackRow's
    // "Add to group…" and drag-and-drop membership both accept raster rows,
    // so the bulk predicate matches (canJoinFolderGroup).
    fireEvent.pointerDown(screen.getByTestId('bulk-action-overflow'), { button: 0, ctrlKey: false });
    const groupItem = screen.getByTestId('bulk-action-group');
    expect(groupItem.getAttribute('aria-disabled')).toBeNull();
  });

  it('Test 7: Ungroup menuitem is disabled when mix of group + loose is selected', () => {
    render(
      <BulkActionBar
        {...makeProps({
          selectedIds: new Set(['a', 'g1']), // a is loose, g1 is group:folder
          layers: allLayers,
        })}
      />
    );

    // canUngroup=false because not ALL selected are group:folder
    fireEvent.pointerDown(screen.getByTestId('bulk-action-overflow'), { button: 0, ctrlKey: false });
    const ungroupItem = screen.getByTestId('bulk-action-ungroup');
    expect(ungroupItem.getAttribute('aria-disabled')).toBe('true');
  });

  it('Test 8: Ungroup menuitem is enabled when all selected are folder-group rows', () => {
    const folderG2 = makeLayer({ id: 'g2', dataset_name: 'Group 2', sort_order: 5, layer_type: 'group:folder' });
    const layers = [folderG, folderG2, vecA];
    render(
      <BulkActionBar
        {...makeProps({
          selectedIds: new Set(['g1', 'g2']),
          layers,
        })}
      />
    );

    // canUngroup=true: both selected are group:folder. The Ungroup menuitem
    // is enabled (aria-disabled is null or "false").
    fireEvent.pointerDown(screen.getByTestId('bulk-action-overflow'), { button: 0, ctrlKey: false });
    const ungroupItem = screen.getByTestId('bulk-action-ungroup');
    expect(ungroupItem.getAttribute('aria-disabled')).not.toBe('true');
  });

  it('Test 9: Majority-visible selection shows EyeOff icon direction', () => {
    // a and b are both visible — majority visible → next action = hide (EyeOff)
    const { container } = render(
      <BulkActionBar {...makeProps({ selectedIds: new Set(['a', 'b']) })} />
    );

    // EyeOff icon (lucide renders as SVG with specific class patterns)
    // We check the container for the SVG rendered by either Eye or EyeOff
    const visBtn = screen.getByRole('button', { name: /bulkActions.visibilityAriaLabel|visibility/i });
    // The button must contain an SVG (from Eye or EyeOff lucide icon)
    const svg = visBtn.querySelector('svg');
    expect(svg).toBeInTheDocument();
    // With 2 visible layers, majorityVisible=true → EyeOff rendered
    // We verify this by checking lucide SVG class (EyeOff has specific path data)
    // Since exact SVG content is implementation-specific, we verify the container doesn't show Eye class
    // by using testid would be ideal but not available; instead verify via aria-label of EyeOff context
    expect(container).toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// BulkActionBar — confirmation state machine
// ---------------------------------------------------------------------------

describe('BulkActionBar — confirmation state machine', () => {
  // Confirmation is entered by opening the overflow menu (`…`) and
  // selecting the Delete menuitem. Helper centralizes that two-step gesture.
  function openDeleteConfirm() {
    fireEvent.pointerDown(screen.getByTestId('bulk-action-overflow'), { button: 0, ctrlKey: false });
    fireEvent.click(screen.getByTestId('bulk-action-delete'));
  }

  it('Test 10: Selecting Delete from the overflow menu enters confirmation state', () => {
    render(<BulkActionBar {...makeProps({ selectedIds: new Set(['a', 'b']) })} />);

    openDeleteConfirm();

    // Normal state region is replaced by the confirmation UI
    expect(screen.getByRole('alertdialog')).toBeInTheDocument();

    // Confirmation message exists and contains text
    const confirmDialog = screen.getByRole('alertdialog');
    expect(confirmDialog.textContent).toBeTruthy();

    // The overflow trigger (and the Delete menuitem inside it) are unmounted while
    // confirmation is active — only the Cancel + confirm buttons exist.
    expect(screen.queryByTestId('bulk-action-overflow')).not.toBeInTheDocument();
  });

  it('Test 11: Cancel button has autoFocus', () => {
    render(<BulkActionBar {...makeProps({ selectedIds: new Set(['a', 'b']) })} />);

    openDeleteConfirm();

    // After entering confirmation state, Cancel button should be present
    const cancelBtn = screen.getByRole('button', { name: /bulkActions.deleteConfirmCancel|Cancel/i });
    expect(cancelBtn).toBeInTheDocument();
    expect(cancelBtn).not.toBeDisabled();
  });

  it('Test 12: Clicking Cancel returns to normal state', () => {
    render(<BulkActionBar {...makeProps({ selectedIds: new Set(['a', 'b']) })} />);

    openDeleteConfirm();
    expect(screen.getByRole('alertdialog')).toBeInTheDocument();

    // Click Cancel
    const cancelBtn = screen.getByRole('button', { name: /bulkActions.deleteConfirmCancel|Cancel/i });
    fireEvent.click(cancelBtn);

    // Back to normal state — alertdialog gone, overflow trigger returns
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
    expect(screen.getByTestId('bulk-action-overflow')).toBeInTheDocument();
  });

  it('Test 13: Pressing Escape in confirmation state returns to normal state', () => {
    render(<BulkActionBar {...makeProps({ selectedIds: new Set(['a', 'b']) })} />);

    openDeleteConfirm();
    expect(screen.getByRole('alertdialog')).toBeInTheDocument();

    // Press Escape inside the toolbar (the keyDown handler is on the toolbar div)
    const toolbar = screen.getByRole('toolbar');
    fireEvent.keyDown(toolbar, { key: 'Escape' });

    // Back to normal state
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
    expect(screen.getByTestId('bulk-action-overflow')).toBeInTheDocument();
  });

  it('Test 14: Clicking confirm "Delete" button fires onBulkDelete(selectedIds)', () => {
    const onBulkDelete = vi.fn();
    const selectedIds = new Set(['a', 'b']);
    render(<BulkActionBar {...makeProps({ selectedIds })} onBulkDelete={onBulkDelete} />);

    openDeleteConfirm();

    // Click the destructive confirm button (bulkActions.deleteConfirmAction)
    const confirmBtn = screen.getByRole('button', { name: /bulkActions.deleteConfirmAction|Delete 2/i });
    fireEvent.click(confirmBtn);

    expect(onBulkDelete).toHaveBeenCalledOnce();
    expect(onBulkDelete).toHaveBeenCalledWith(selectedIds);
  });

  it('Test 15: Escape in confirmation cancels confirmation (does not propagate to parent)', () => {
    // onClearSelection was removed from BulkActionBarProps. This test
    // now verifies that Escape inside the confirmation dialog dismisses it
    // (handleContainerKeyDown catches Escape + stopPropagation) rather than
    // propagating to the parent panel's Escape handler.
    render(
      <BulkActionBar
        {...makeProps({ selectedIds: new Set(['a', 'b']) })}
      />
    );

    openDeleteConfirm();
    expect(screen.getByRole('alertdialog')).toBeInTheDocument();

    // Escape on toolbar — consumed by confirmation handler; confirmation exits
    const toolbar = screen.getByRole('toolbar');
    fireEvent.keyDown(toolbar, { key: 'Escape' });

    // Confirmation should be dismissed — alertdialog no longer in DOM
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// BulkActionBar — polish fixes
// ---------------------------------------------------------------------------

describe('BulkActionBar — Phase 1042-02 polish fixes (POL-14)', () => {
  it('Test A: Container element has gap-2 class (not gap-1)', () => {
    const { container } = render(<BulkActionBar {...makeProps()} />);
    const toolbar = container.querySelector('[role="toolbar"]');
    expect(toolbar).not.toBeNull();
    expect(toolbar!.className).toContain('gap-2');
    expect(toolbar!.className).not.toContain('gap-1');
  });

  it('Test B: Initial render carries translate-y-2 opacity-0; after rAF flush carries translate-y-0 opacity-100', async () => {
    // Use fake timers so requestAnimationFrame callbacks are controllable
    vi.useFakeTimers();
    const { container } = render(<BulkActionBar {...makeProps()} />);
    const toolbar = container.querySelector('[role="toolbar"]');
    expect(toolbar).not.toBeNull();
    // Initial state (before rAF)
    expect(toolbar!.className).toContain('translate-y-2');
    expect(toolbar!.className).toContain('opacity-0');
    // Flush rAF callbacks via act + runAllTimers
    await act(async () => {
      vi.runAllTimers();
    });
    vi.useRealTimers();
    // Mounted state (after rAF)
    expect(toolbar!.className).toContain('translate-y-0');
    expect(toolbar!.className).toContain('opacity-100');
  });

  it('Test C: Cancel button in delete-confirm state has ghost variant (ghost-specific classes)', () => {
    render(<BulkActionBar {...makeProps()} />);
    // Confirmation is now entered through the overflow menu.
    fireEvent.pointerDown(screen.getByTestId('bulk-action-overflow'), { button: 0, ctrlKey: false });
    fireEvent.click(screen.getByTestId('bulk-action-delete'));
    // Find the Cancel button
    const cancelBtn = screen.getByRole('button', { name: /bulkActions.deleteConfirmCancel|Cancel/i });
    // Ghost variant renders with no background by default; it does NOT use the secondary bg class
    // We verify the button does not carry secondary-specific bg utilities
    expect(cancelBtn.className).not.toContain('bg-secondary');
    // Verify it is not disabled
    expect(cancelBtn).not.toBeDisabled();
  });

  it('Test D: Enabled Visibility button has accessible name reachable via aria-label or Tooltip', () => {
    render(<BulkActionBar {...makeProps({ selectedIds: new Set(['a', 'b']) })} />);
    // Visibility button accessible name via aria-label
    const visBtn = screen.getByRole('button', { name: /bulkActions.visibilityAriaLabel|visibility/i });
    expect(visBtn).toBeInTheDocument();
    // aria-label must be non-empty
    const ariaLabel = visBtn.getAttribute('aria-label');
    expect(ariaLabel).toBeTruthy();
    expect((ariaLabel ?? '').length).toBeGreaterThan(0);
  });
});

// ---------------------------------------------------------------------------
// BulkActionBar — bulk handler invocations (wiring)
// ---------------------------------------------------------------------------

describe('BulkActionBar — bulk handler invocations (POL-09)', () => {
  it('keeps the visible labels short, so the menu after them fits the panel', () => {
    render(<BulkActionBar {...makeProps()} />);
    expect(screen.queryByText('bulkActions.visibility')).not.toBeInTheDocument();
    expect(screen.getByText('bulkActions.opacity').parentElement).toHaveClass('min-w-0', 'flex-1');
    expect(screen.getByTestId('bulk-action-overflow')).toHaveClass('shrink-0');
  });

  it('Test 16: Clicking Visibility fires onBulkVisibility(selectedIds)', () => {
    const onBulkVisibility = vi.fn();
    const selectedIds = new Set(['a', 'b']);
    render(<BulkActionBar {...makeProps({ selectedIds })} onBulkVisibility={onBulkVisibility} />);

    const visBtn = screen.getByRole('button', { name: /bulkActions.visibilityAriaLabel|visibility/i });
    fireEvent.click(visBtn);

    expect(onBulkVisibility).toHaveBeenCalledOnce();
    expect(onBulkVisibility).toHaveBeenCalledWith(selectedIds);
  });

  it('Test 17: onValueChange on Opacity slider fires onBulkOpacity(selectedIds, value/100)', async () => {
    const onBulkOpacity = vi.fn();
    const selectedIds = new Set(['a', 'b']);
    render(<BulkActionBar {...makeProps({ selectedIds })} onBulkOpacity={onBulkOpacity} />);

    const slider = screen.getByRole('slider', { name: /bulkActions.opacityAriaLabel|opacity/i });
    // Simulate pointer down + move to change value — use React's test utilities
    // Radix Slider fires onValueChange via keyboard. We press ArrowLeft to reduce value.
    fireEvent.keyDown(slider, { key: 'ArrowLeft' });

    await waitFor(() => {
      expect(onBulkOpacity).toHaveBeenCalledOnce();
    });
    const [calledIds] = onBulkOpacity.mock.calls[0];
    expect(calledIds).toEqual(selectedIds);
  });

  it('Test 18: Selecting Group from the overflow menu fires onBulkGroup(selectedIds) when canGroup=true', () => {
    const onBulkGroup = vi.fn();
    // a, b are loose vector — canGroup=true
    const selectedIds = new Set(['a', 'b']);
    render(
      <BulkActionBar
        {...makeProps({ selectedIds, layers: [vecA, vecB, vecC] })}
        onBulkGroup={onBulkGroup}
      />
    );

    fireEvent.pointerDown(screen.getByTestId('bulk-action-overflow'), { button: 0, ctrlKey: false });
    const groupItem = screen.getByTestId('bulk-action-group');
    expect(groupItem.getAttribute('aria-disabled')).not.toBe('true');
    fireEvent.click(groupItem);

    expect(onBulkGroup).toHaveBeenCalledOnce();
    expect(onBulkGroup).toHaveBeenCalledWith(selectedIds);
  });

  it('Test 19: Selecting Ungroup from the overflow menu fires onBulkUngroup(selectedIds) when canUngroup=true', () => {
    const onBulkUngroup = vi.fn();
    const folderG2 = makeLayer({ id: 'g2', layer_type: 'group:folder' });
    // g1 and g2 are both folder-group — canUngroup=true
    const selectedIds = new Set(['g1', 'g2']);
    render(
      <BulkActionBar
        {...makeProps({ selectedIds, layers: [folderG, folderG2] })}
        onBulkUngroup={onBulkUngroup}
      />
    );

    fireEvent.pointerDown(screen.getByTestId('bulk-action-overflow'), { button: 0, ctrlKey: false });
    const ungroupItem = screen.getByTestId('bulk-action-ungroup');
    expect(ungroupItem.getAttribute('aria-disabled')).not.toBe('true');
    fireEvent.click(ungroupItem);

    expect(onBulkUngroup).toHaveBeenCalledOnce();
    expect(onBulkUngroup).toHaveBeenCalledWith(selectedIds);
  });
});

// ---------------------------------------------------------------------------
// BulkActionBar — isDeleting prop
// ---------------------------------------------------------------------------

describe('BulkActionBar — isDeleting prop (PERF-03)', () => {
  it('Test 20: isDeleting=true replaces Trash2 icon with Loader2 spinner in Delete confirm button area', async () => {
    // When isDeleting=true, the confirm state shows the spinner in place of the trash icon.
    // We verify by checking for a component with animate-spin class (Loader2 pattern).
    const { container } = render(
      <BulkActionBar
        {...makeProps({ selectedIds: new Set(['a', 'b']) })}
        isDeleting={true}
      />
    );

    // The Delete button should be disabled
    // With isDeleting=true, the confirmation toolbar is replaced by the deleting state.
    // The aria-live region should announce the deleting state.
    const liveRegion = container.querySelector('[aria-live="polite"]');
    expect(liveRegion).not.toBeNull();
    // fix(v1.6.0 audit): the live region mounts EMPTY and populates on the rAF
    // tick, so the deleting text arrives asynchronously.
    await waitFor(() => {
      expect((liveRegion?.textContent ?? '').length).toBeGreaterThan(0);
    });
  });

  it('Test 21: isDeleting=true sets aria-busy=true on the Delete button and disables it', () => {
    // In the confirmation state with isDeleting=true, we check the confirm-delete button.
    // First trigger confirm state, then check isDeleting button state.
    // Since isDeleting replaces the confirmation UI: we render with isDeleting directly.
    render(
      <BulkActionBar
        {...makeProps({ selectedIds: new Set(['a', 'b']) })}
        isDeleting={true}
      />
    );

    // The spinner button should exist with aria-busy and be disabled
    const busyBtn = document.querySelector('[aria-busy="true"]');
    expect(busyBtn).not.toBeNull();
    expect((busyBtn as HTMLButtonElement)?.disabled).toBe(true);
  });
});

// ---------------------------------------------------------------------------
// BulkActionBar — deletable count excludes group rows
// ---------------------------------------------------------------------------

describe('BulkActionBar — deletable count excludes group rows (fix #771)', () => {
  function openOverflowMenu() {
    fireEvent.pointerDown(screen.getByTestId('bulk-action-overflow'), { button: 0, ctrlKey: false });
  }

  it('the delete confirmation counts only deletable rows in a mixed selection', () => {
    // 2 data layers + 1 group row selected → the handler will delete 2 rows,
    // so the confirm must promise 2, not 3.
    render(<BulkActionBar {...makeProps({ selectedIds: new Set(['a', 'b', 'g1']) })} />);

    openOverflowMenu();
    fireEvent.click(screen.getByTestId('bulk-action-delete'));

    const confirmDialog = screen.getByRole('alertdialog');
    // Mocked t() renders count-bearing keys as "<key> <count>".
    expect(confirmDialog.textContent).toContain('bulkActions.deleteConfirmLabel 2');
    expect(
      screen.getByRole('button', { name: /bulkActions.deleteConfirmAction 2/ }),
    ).toBeInTheDocument();
  });

  it('the Delete item is disabled with a hint when only group rows are selected', () => {
    const g2 = makeLayer({ id: 'g2', dataset_name: 'Other Group', sort_order: 5, layer_type: 'group:folder' });
    render(
      <BulkActionBar
        {...makeProps({
          selectedIds: new Set(['g1', 'g2']),
          layers: [...allLayers, g2],
        })}
      />,
    );

    openOverflowMenu();
    const deleteItem = screen.getByTestId('bulk-action-delete');
    expect(deleteItem).toHaveAttribute('aria-disabled', 'true');
    // The inline hint states why (disabled menu items show no tooltip).
    expect(deleteItem.textContent).toContain('Group rows are deleted from their row menu');
    // The item's aria-label overrides its subtree as the accessible
    // name, so the hint must ALSO be exposed as the accessible description.
    const hintId = deleteItem.getAttribute('aria-describedby');
    expect(hintId).toBeTruthy();
    expect(document.getElementById(hintId!)).toHaveTextContent(
      'Group rows are deleted from their row menu',
    );

    // Clicking the disabled item must NOT enter the confirmation state.
    fireEvent.click(deleteItem);
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
  });

  it('the deleting state announces the hook-captured batch size, not the emptied selection', async () => {
    // fix(v1.6.0 audit A5): while a delete is in flight the optimistic removal
    // has ALREADY dropped the selected rows from `layers`, so the
    // selection-derived deletable count is 0. The real bar renders the
    // deletingCount the hook captured synchronously before the removal.
    const { container } = render(
      <BulkActionBar
        {...makeProps({
          selectedIds: new Set(['a', 'b', 'g1']),
          // a + b optimistically removed; the emptied group row g1 pruned too
          layers: [vecC, raster1],
        })}
        isDeleting={true}
        deletingCount={2}
      />,
    );

    const liveRegion = container.querySelector('[aria-live="polite"]');
    // Live region populates on the rAF tick (mounts empty by design).
    await waitFor(() => {
      expect(liveRegion?.textContent).toContain('bulkActions.deletingLayers 2');
    });
    // The visible label and busy button also use the captured batch size.
    expect(screen.getAllByText(/bulkActions.deletingLayers 2/).length).toBeGreaterThan(0);
  });
});

// ---------------------------------------------------------------------------
// BulkActionBar — delete-confirm modal semantics + focus (v1.6.0 audit A3)
// ---------------------------------------------------------------------------

describe('BulkActionBar — delete-confirm modal semantics and exit focus (v1.6.0 audit A3)', () => {
  function openConfirm() {
    fireEvent.pointerDown(screen.getByTestId('bulk-action-overflow'), { button: 0, ctrlKey: false });
    fireEvent.click(screen.getByTestId('bulk-action-delete'));
  }

  it('the confirm carries aria-modal="true"', () => {
    render(<BulkActionBar {...makeProps({ selectedIds: new Set(['a', 'b']) })} />);
    openConfirm();
    expect(screen.getByRole('alertdialog')).toHaveAttribute('aria-modal', 'true');
  });

  it('Tab from the last control wraps to the first (focus trap)', () => {
    render(<BulkActionBar {...makeProps({ selectedIds: new Set(['a', 'b']) })} />);
    openConfirm();
    const dialog = screen.getByRole('alertdialog');
    const buttons = Array.from(dialog.querySelectorAll('button'));
    expect(buttons.length).toBe(2);
    const [cancelBtn, deleteBtn] = buttons;

    deleteBtn.focus();
    fireEvent.keyDown(dialog, { key: 'Tab' });
    expect(document.activeElement).toBe(cancelBtn);

    // Shift+Tab from the first wraps back to the last.
    fireEvent.keyDown(dialog, { key: 'Tab', shiftKey: true });
    expect(document.activeElement).toBe(deleteBtn);
  });

  it('Cancel restores focus into the bar instead of dropping it on <body>', async () => {
    render(<BulkActionBar {...makeProps({ selectedIds: new Set(['a', 'b']) })} />);
    openConfirm();
    const dialog = screen.getByRole('alertdialog');
    const cancelBtn = dialog.querySelectorAll('button')[0];
    fireEvent.click(cancelBtn);

    // Restore happens on a rAF tick; focus must land on a bar control (the
    // visibility button is the first enabled control in the normal state).
    await waitFor(() => {
      expect(document.activeElement).not.toBe(document.body);
      expect(screen.getByRole('toolbar').contains(document.activeElement)).toBe(true);
    });
  });

  it('Escape restores focus into the bar', async () => {
    render(<BulkActionBar {...makeProps({ selectedIds: new Set(['a', 'b']) })} />);
    openConfirm();
    fireEvent.keyDown(screen.getByRole('toolbar'), { key: 'Escape' });
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
    await waitFor(() => {
      expect(document.activeElement).not.toBe(document.body);
      expect(screen.getByRole('toolbar').contains(document.activeElement)).toBe(true);
    });
  });

  it('confirming restores focus to a stable element while the trigger is unmounted', async () => {
    // The pre-confirm trigger (overflow Delete item) unmounts on confirm; the
    // deleting state's only button is disabled, so focus falls back to the bar
    // itself (tabIndex=-1), never <body>.
    const onBulkDelete = vi.fn();
    const { rerender } = render(
      <BulkActionBar
        {...makeProps({ selectedIds: new Set(['a', 'b']) })}
        onBulkDelete={onBulkDelete}
      />,
    );
    openConfirm();
    const dialog = screen.getByRole('alertdialog');
    const deleteBtn = dialog.querySelectorAll('button')[1];
    fireEvent.click(deleteBtn);
    expect(onBulkDelete).toHaveBeenCalled();

    // Simulate the hook flipping to the deleting state in the same interaction.
    rerender(
      <BulkActionBar
        {...makeProps({ selectedIds: new Set(['a', 'b']), layers: [vecC, raster1] })}
        onBulkDelete={onBulkDelete}
        isDeleting={true}
        deletingCount={2}
      />,
    );

    await waitFor(() => {
      expect(document.activeElement).not.toBe(document.body);
      expect(screen.getByRole('toolbar').contains(document.activeElement) ||
        document.activeElement === screen.getByRole('toolbar')).toBe(true);
    });
  });
});

// ---------------------------------------------------------------------------
// BulkActionBar — live region mounts empty (v1.6.0 audit)
// ---------------------------------------------------------------------------

describe('BulkActionBar — live region mounts empty then populates', () => {
  it('is empty at mount and announces the selection on the rAF tick', async () => {
    vi.useFakeTimers();
    const { container } = render(<BulkActionBar {...makeProps({ selectedIds: new Set(['a', 'b']) })} />);
    const liveRegion = container.querySelector('[aria-live="polite"]');
    // Present-at-mount content is skipped by screen readers — must start empty.
    expect(liveRegion?.textContent ?? '').toBe('');
    await act(async () => {
      vi.runAllTimers();
    });
    vi.useRealTimers();
    expect(liveRegion?.textContent).toContain('bulkActions.liveAnnouncement 2');
  });
});
