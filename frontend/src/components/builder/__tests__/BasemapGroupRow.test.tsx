import { fireEvent, render, screen } from '@/test/test-utils';
import userEvent from '@testing-library/user-event';
import { BasemapGroupRow } from '../BasemapGroupRow';
import type { DraggableAttributes, DraggableSyntheticListeners } from '@dnd-kit/core';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, options?: { defaultValue?: string } & Record<string, unknown>) => {
      if (options?.defaultValue !== undefined) {
        let result = options.defaultValue as string;
        const params = options as Record<string, unknown>;
        Object.keys(params).forEach((k) => {
          if (k !== 'defaultValue') {
            result = result.replace(`{{${k}}}`, String(params[k]));
          }
        });
        return result;
      }
      return key;
    },
  }),
}));

vi.mock('@/components/map/layer-icons', () => ({
  ColorizedGeometryIcon: ({ layerId }: { layerId: string }) => (
    <span data-testid={`type-icon-${layerId}`} />
  ),
  // StackRow's type icon is now the shared LayerTypeIcon.
  LayerTypeIcon: ({ iconId }: { iconId: string }) => (
    <span data-testid={`type-icon-${iconId}`} />
  ),
  getLayerColors: () => ({ fill: '#000', stroke: '#fff', outline: '#000' }),
  extractStyleHints: () => ({}),
}));

beforeAll(() => {
  vi.stubGlobal('ResizeObserver', class ResizeObserver {
    observe() {}
    unobserve() {}
    disconnect() {}
  });
});

function makeDragHandleProps() {
  const attributes: DraggableAttributes = {
    role: 'button',
    tabIndex: 0,
    'aria-pressed': false,
    'aria-roledescription': 'sortable',
    'aria-describedby': 'dnd-desc',
    'aria-disabled': false,
  };
  const listeners: DraggableSyntheticListeners = {};
  const setActivatorNodeRef = vi.fn();
  return { attributes, listeners, setActivatorNodeRef };
}

function defaultProps(overrides: Partial<React.ComponentProps<typeof BasemapGroupRow>> = {}) {
  return {
    groupId: 'basemap-group-1',
    presetName: 'Positron',
    providerLabel: 'OpenFreeMap',
    visible: true,
    selected: false,
    isExpanded: false,
    isDragging: false,
    dragHandleProps: makeDragHandleProps(),
    onSelectGroup: vi.fn(),
    onToggleExpand: vi.fn(),
    onToggleVisibility: vi.fn(),
    onSwapBasemap: vi.fn(),
    onResetAppearance: vi.fn(),
    ...overrides,
  };
}

// a11y(v1.6.0 audit A7, WCAG 2.1.1): Enter on the basemap caret was dead — the
// row-container keydown preventDefaulted Enter/Space from descendants.
describe('BasemapGroupRow keyboard operability (v1.6.0 audit A7)', () => {
  it('Enter on the focused caret toggles expansion instead of selecting the row', async () => {
    const user = userEvent.setup();
    const onToggleExpand = vi.fn();
    const onSelectGroup = vi.fn();
    render(<BasemapGroupRow {...defaultProps({ groupId: 'bm', onToggleExpand, onSelectGroup })} />);

    const caret = screen.getByRole('button', { name: 'Toggle basemap group' });
    caret.focus();
    await user.keyboard('{Enter}');

    expect(onToggleExpand).toHaveBeenCalledOnce();
    expect(onToggleExpand).toHaveBeenCalledWith('bm');
    expect(onSelectGroup).not.toHaveBeenCalled();
  });

  it('Space on the focused eye toggles visibility instead of selecting the row', async () => {
    const user = userEvent.setup();
    const onToggleVisibility = vi.fn();
    const onSelectGroup = vi.fn();
    render(<BasemapGroupRow {...defaultProps({ groupId: 'bm', onToggleVisibility, onSelectGroup })} />);

    const eye = screen.getByRole('button', { name: /Toggle visibility/i });
    eye.focus();
    await user.keyboard(' ');

    expect(onToggleVisibility).toHaveBeenCalledOnce();
    expect(onToggleVisibility).toHaveBeenCalledWith('bm');
    expect(onSelectGroup).not.toHaveBeenCalled();
  });

  it('Enter on the row container itself still selects the basemap group', () => {
    const onSelectGroup = vi.fn();
    render(<BasemapGroupRow {...defaultProps({ groupId: 'bm', onSelectGroup })} />);

    fireEvent.keyDown(document.getElementById('stack-row-bm')!, { key: 'Enter' });
    expect(onSelectGroup).toHaveBeenCalledWith('bm');
  });
});

describe('BasemapGroupRow', () => {
  it('reserves touch drag gestures on the grip only while reordering is available', () => {
    const onPointerDown = vi.fn();
    const dragHandleProps = { ...makeDragHandleProps(), listeners: { onPointerDown } };
    const props = defaultProps({ dragHandleProps });
    const { rerender } = render(<BasemapGroupRow {...props} />);
    const grip = screen.getByRole('button', { name: 'Drag to reorder basemap' });
    const row = document.getElementById(`stack-row-${props.groupId}`)!;

    expect(getComputedStyle(grip).touchAction).toBe('none');
    expect(getComputedStyle(row).touchAction).not.toBe('none');
    fireEvent.pointerDown(grip, { pointerType: 'touch' });
    expect(onPointerDown).toHaveBeenCalledOnce();

    rerender(<BasemapGroupRow {...props} isMultiSelectionActive />);
    expect(getComputedStyle(grip).touchAction).not.toBe('none');
    fireEvent.pointerDown(grip, { pointerType: 'touch' });
    expect(onPointerDown).toHaveBeenCalledOnce();
  });

  it('Test 1: renders with ⊞ glyph in the type-icon cell', () => {
    render(<BasemapGroupRow {...defaultProps()} />);
    const typeIcon = screen.getByText('⊞');
    expect(typeIcon).toBeInTheDocument();
    expect(typeIcon).toHaveAttribute('aria-hidden', 'true');
    expect(typeIcon.tagName.toLowerCase()).toBe('span');
  });

  it('Test 2: caret button has aria-expanded and aria-controls', () => {
    const props = defaultProps({ groupId: 'grp-1', isExpanded: false });
    render(<BasemapGroupRow {...props} />);
    // Find caret by aria-expanded
    const buttons = screen.getAllByRole('button');
    const caretBtn = buttons.find((b) => b.hasAttribute('aria-expanded'));
    expect(caretBtn).toBeTruthy();
    expect(caretBtn).toHaveAttribute('aria-expanded', 'false');
    expect(caretBtn).toHaveAttribute('aria-controls', 'basemap-group-children-grp-1');
  });

  it('Test 3: caret click calls onToggleExpand but NOT onSelectGroup', () => {
    const onToggleExpand = vi.fn();
    const onSelectGroup = vi.fn();
    render(<BasemapGroupRow {...defaultProps({ groupId: 'grp-2', onToggleExpand, onSelectGroup })} />);

    const buttons = screen.getAllByRole('button');
    const caretBtn = buttons.find((b) => b.hasAttribute('aria-expanded'));
    expect(caretBtn).toBeTruthy();
    fireEvent.click(caretBtn!);

    expect(onToggleExpand).toHaveBeenCalledOnce();
    expect(onToggleExpand).toHaveBeenCalledWith('grp-2');
    expect(onSelectGroup).not.toHaveBeenCalled();
  });

  it('Test 4: row body click calls onSelectGroup(groupId)', () => {
    const onSelectGroup = vi.fn();
    render(<BasemapGroupRow {...defaultProps({ groupId: 'grp-3', onSelectGroup })} />);

    // Click on the row name (which is in the row body)
    const nameSpan = screen.getByText(/Basemap · Positron/);
    fireEvent.click(nameSpan);

    expect(onSelectGroup).toHaveBeenCalledOnce();
    expect(onSelectGroup).toHaveBeenCalledWith('grp-3');
  });

  // Regression coverage:
  // The fix guards handleRowClick + onKeyDown against firing onSelectGroup
  // during multi-selection (which would unmount the BulkActionBar mid-selection).
  // These tests pin that contract so a future refactor cannot silently re-introduce
  // the bug by removing the isMultiSelectionActive branch.
  it('Test 4b: Phase 1051 CR-02 row click during multi-selection does NOT fire onSelectGroup', () => {
    const onSelectGroup = vi.fn();
    render(
      <BasemapGroupRow
        {...defaultProps({ groupId: 'grp-ms', onSelectGroup, isMultiSelectionActive: true })}
      />,
    );

    const nameSpan = screen.getByText(/Basemap · Positron/);
    fireEvent.click(nameSpan);

    expect(onSelectGroup).not.toHaveBeenCalled();
  });

  it('Test 4c: Phase 1051 CR-02 Enter/Space keydown during multi-selection does NOT fire onSelectGroup', () => {
    const onSelectGroup = vi.fn();
    render(
      <BasemapGroupRow
        {...defaultProps({ groupId: 'grp-ms', onSelectGroup, isMultiSelectionActive: true })}
      />,
    );

    const row = document.getElementById('stack-row-grp-ms')!;
    expect(row).toBeInTheDocument();
    fireEvent.keyDown(row, { key: 'Enter' });
    fireEvent.keyDown(row, { key: ' ' });

    expect(onSelectGroup).not.toHaveBeenCalled();
  });

  it('Test 5: kebab menu contains exactly "Swap basemap" and "Reset appearance" only', () => {
    render(<BasemapGroupRow {...defaultProps()} />);

    const kebabTrigger = screen.getByRole('button', { name: /options/i });
    fireEvent.pointerDown(kebabTrigger, { button: 0, ctrlKey: false });

    const menuItems = screen.getAllByRole('menuitem');
    const menuTexts = menuItems.map((item) => item.textContent?.trim());
    expect(menuTexts).toContain('Swap basemap');
    expect(menuTexts).toContain('Reset appearance');
    // Should NOT contain other items
    expect(menuTexts).not.toContain('Rename');
    expect(menuTexts).not.toContain('Duplicate');
    expect(menuTexts).not.toContain('Delete');
    expect(menuTexts).not.toContain('Add to group');
    expect(menuItems).toHaveLength(2);
  });

  it('Test 6: kebab "Swap basemap" item click calls onSwapBasemap()', () => {
    const onSwapBasemap = vi.fn();
    render(<BasemapGroupRow {...defaultProps({ onSwapBasemap })} />);

    fireEvent.pointerDown(screen.getByRole('button', { name: /options/i }), { button: 0, ctrlKey: false });
    fireEvent.click(screen.getByRole('menuitem', { name: /Swap basemap/i }));

    expect(onSwapBasemap).toHaveBeenCalledOnce();
  });

  it('Test 7: kebab "Reset appearance" item click calls onResetAppearance()', () => {
    const onResetAppearance = vi.fn();
    render(<BasemapGroupRow {...defaultProps({ onResetAppearance })} />);

    fireEvent.pointerDown(screen.getByRole('button', { name: /options/i }), { button: 0, ctrlKey: false });
    fireEvent.click(screen.getByRole('menuitem', { name: /Reset appearance/i }));

    expect(onResetAppearance).toHaveBeenCalledOnce();
  });

  // "Reset appearance" disables (with an inline reason) when the
  // basemap has no appearance customizations to reset.
  it('Test 7b: "Reset appearance" is disabled with a reason when hasCustomAppearance=false', () => {
    const onResetAppearance = vi.fn();
    render(
      <BasemapGroupRow {...defaultProps({ onResetAppearance, hasCustomAppearance: false })} />,
    );

    fireEvent.pointerDown(screen.getByRole('button', { name: /options/i }), { button: 0, ctrlKey: false });
    const resetItem = screen.getByTestId('basemap-reset-appearance');
    expect(resetItem).toHaveAttribute('data-disabled');
    expect(screen.getByText('Appearance is already at defaults')).toBeInTheDocument();

    fireEvent.click(resetItem);
    expect(onResetAppearance).not.toHaveBeenCalled();
  });

  it('Test 8: row name renders "Basemap · {presetName}" with provider label at muted weight', () => {
    render(<BasemapGroupRow {...defaultProps({ presetName: 'Positron', providerLabel: 'OpenFreeMap' })} />);

    // Main name text
    expect(screen.getByText(/Basemap · Positron/)).toBeInTheDocument();
    // Provider label appears as muted span
    expect(screen.getByText(/OpenFreeMap/)).toBeInTheDocument();
    const providerSpan = screen.getByText(/OpenFreeMap/);
    expect(providerSpan.className).toContain('muted');
  });

  it('Test 10: eye toggle calls onToggleVisibility(groupId) and stopPropagation prevents row click', () => {
    const onToggleVisibility = vi.fn();
    const onSelectGroup = vi.fn();
    render(<BasemapGroupRow {...defaultProps({ groupId: 'grp-eye', onToggleVisibility, onSelectGroup })} />);

    const eyeBtn = screen.getByRole('button', { name: /Toggle visibility/i });
    fireEvent.click(eyeBtn);

    expect(onToggleVisibility).toHaveBeenCalledOnce();
    expect(onToggleVisibility).toHaveBeenCalledWith('grp-eye');
    expect(onSelectGroup).not.toHaveBeenCalled();
  });

  // Visibility toggle exposes aria-pressed reflecting visible state.
  it('Test 10b: eye toggle has aria-pressed=true when visible=true', () => {
    render(<BasemapGroupRow {...defaultProps({ visible: true })} />);
    const eyeBtn = screen.getByRole('button', { name: /Toggle visibility/i, pressed: true });
    expect(eyeBtn).toBeInTheDocument();
  });

  it('Test 10c: eye toggle has aria-pressed=false when visible=false', () => {
    render(<BasemapGroupRow {...defaultProps({ visible: false })} />);
    const eyeBtn = screen.getByRole('button', { name: /Toggle visibility/i, pressed: false });
    expect(eyeBtn).toBeInTheDocument();
  });

  // The dead visibilityDisabled locked-eye branch was
  // removed (no call site ever passed it). Former tests 10d/10e that exercised
  // that branch are deleted; Test 10f below pins the production default.
  it('Test 10f: the eye is an enabled button (no locked glyph) and toggles', () => {
    const onToggleVisibility = vi.fn();
    render(
      <BasemapGroupRow
        {...defaultProps({ groupId: 'grp-default', onToggleVisibility })}
      />,
    );

    // No locked glyph in the default (production) configuration.
    expect(screen.queryByTestId('basemap-visibility-locked')).not.toBeInTheDocument();

    // The eye renders as an enabled, interactive button that fires the toggle.
    const eyeBtn = screen.getByRole('button', { name: /Toggle visibility/i });
    expect(eyeBtn).toBeInTheDocument();
    fireEvent.click(eyeBtn);
    expect(onToggleVisibility).toHaveBeenCalledOnce();
    expect(onToggleVisibility).toHaveBeenCalledWith('grp-default');
  });

  it('Test 11: when isExpanded=true caret has rotate-90; when false no rotate class', () => {
    const { rerender } = render(<BasemapGroupRow {...defaultProps({ isExpanded: false })} />);
    const buttons = screen.getAllByRole('button');
    let caretBtn = buttons.find((b) => b.hasAttribute('aria-expanded'));
    expect(caretBtn?.className).not.toContain('rotate-90');

    rerender(<BasemapGroupRow {...defaultProps({ isExpanded: true })} />);
    const buttonsAfter = screen.getAllByRole('button');
    caretBtn = buttonsAfter.find((b) => b.hasAttribute('aria-expanded'));
    expect(caretBtn?.className).toContain('rotate-90');
  });

  it('Test 12: row has id="stack-row-{groupId}" for focus-return', () => {
    render(<BasemapGroupRow {...defaultProps({ groupId: 'focus-group' })} />);
    const row = document.getElementById('stack-row-focus-group');
    expect(row).toBeInTheDocument();
  });

  // Caret hit-target ≥24×24 via h-6 w-6 + -mx-1, ChevronRight Lucide glyph.
  // jsdom cannot measure getBoundingClientRect reliably (per critical_planning_directive #10);
  // tests assert className tokens and SVG presence — Playwright MCP measures actual rendered geometry.
  describe('UX-01: caret hit-target & icon', () => {
    it('Test 13: caret button has h-6 w-6 (≥24px hit area) and -mx-1 (negative margin overflow within 16px grid column)', () => {
      render(<BasemapGroupRow {...defaultProps()} />);
      const caretBtn = screen
        .getAllByRole('button')
        .find((b) => b.hasAttribute('aria-expanded'));
      expect(caretBtn).toBeTruthy();
      // Hit target dimensions
      expect(caretBtn!.className).toContain('h-6');
      expect(caretBtn!.className).toContain('w-6');
      // Negative horizontal margin extends visual box within 16px grid column
      expect(caretBtn!.className).toContain('-mx-1');
      // Flex centering for icon alignment within hit target
      expect(caretBtn!.className).toContain('flex');
      expect(caretBtn!.className).toContain('items-center');
      expect(caretBtn!.className).toContain('justify-center');
    });

    it('Test 14: caret button renders a Lucide ChevronRight SVG (not the ▸ text glyph)', () => {
      render(<BasemapGroupRow {...defaultProps()} />);
      const caretBtn = screen
        .getAllByRole('button')
        .find((b) => b.hasAttribute('aria-expanded'));
      expect(caretBtn).toBeTruthy();
      // Lucide icons render as <svg class="lucide lucide-chevron-right ...">
      const svg = caretBtn!.querySelector('svg');
      expect(svg).toBeTruthy();
      expect(svg!.getAttribute('class')).toMatch(/lucide-chevron-right/);
      // ≥16 px visible glyph
      expect(svg!.getAttribute('class')).toMatch(/h-4/);
      expect(svg!.getAttribute('class')).toMatch(/w-4/);
      // Text glyph removed
      expect(caretBtn!.textContent?.trim()).not.toContain('▸');
    });

    it('Test 15: caret still rotates 90deg when isExpanded=true (animation preserved)', () => {
      const { rerender } = render(<BasemapGroupRow {...defaultProps({ isExpanded: false })} />);
      let caretBtn = screen
        .getAllByRole('button')
        .find((b) => b.hasAttribute('aria-expanded'));
      expect(caretBtn?.className).not.toContain('rotate-90');

      rerender(<BasemapGroupRow {...defaultProps({ isExpanded: true })} />);
      caretBtn = screen
        .getAllByRole('button')
        .find((b) => b.hasAttribute('aria-expanded'));
      expect(caretBtn?.className).toContain('rotate-90');
    });

    it('Test 16: caret aria-expanded reflects isExpanded state', () => {
      const { rerender } = render(<BasemapGroupRow {...defaultProps({ isExpanded: false })} />);
      let caretBtn = screen
        .getAllByRole('button')
        .find((b) => b.hasAttribute('aria-expanded'));
      expect(caretBtn).toHaveAttribute('aria-expanded', 'false');

      rerender(<BasemapGroupRow {...defaultProps({ isExpanded: true })} />);
      caretBtn = screen
        .getAllByRole('button')
        .find((b) => b.hasAttribute('aria-expanded'));
      expect(caretBtn).toHaveAttribute('aria-expanded', 'true');
    });
  });
});
