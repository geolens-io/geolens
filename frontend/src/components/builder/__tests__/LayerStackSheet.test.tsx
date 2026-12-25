import { useState } from 'react';
import { flushSync } from 'react-dom';
import { DndContext, KeyboardSensor, useSensor, useSensors } from '@dnd-kit/core';
import { sortableKeyboardCoordinates } from '@dnd-kit/sortable';
import userEvent, { type UserEvent } from '@testing-library/user-event';
import { act, render, screen, waitFor, within } from '@/test/test-utils';
import type { MapLayerResponse } from '@/types/api';
import { LayerStackSheet } from '../LayerStackSheet';
import { UnifiedStackPanel } from '../UnifiedStackPanel';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, options?: { defaultValue?: string } & Record<string, unknown>) =>
      Object.entries(options ?? {}).reduce(
        (text, [name, value]) => text.replace(`{{${name}}}`, String(value)),
        options?.defaultValue ?? key,
      ),
  }),
}));

vi.mock('@/components/map/layer-icons', () => ({
  LayerTypeIcon: () => <span />,
}));

beforeAll(() => {
  vi.stubGlobal('ResizeObserver', class ResizeObserver {
    observe() {}
    unobserve() {}
    disconnect() {}
  });
});

function makeLayer(id: string, name: string, extra: Record<string, unknown> = {}): MapLayerResponse {
  return {
    id,
    dataset_id: `dataset-${id}`,
    dataset_name: name,
    dataset_geometry_type: 'POLYGON',
    dataset_table_name: id,
    dataset_extent_bbox: [0, 0, 1, 1],
    dataset_column_info: null,
    dataset_feature_count: null,
    dataset_sample_values: null,
    display_name: name,
    sort_order: 0,
    visible: true,
    opacity: 1,
    paint: {},
    layout: {},
    filter: null,
    label_config: null,
    popup_config: null,
    style_config: null,
    layer_type: null,
    dataset_record_type: 'vector_dataset',
    show_in_legend: true,
    is_dem: false,
    dem_vertical_units: null,
    ...extra,
  } as unknown as MapLayerResponse;
}

const LAYERS = [
  makeLayer('parks', 'Parks'),
  makeLayer('roads', 'Roads'),
  makeLayer('group', 'Transit', { layer_type: 'group:folder', dataset_id: null }),
  makeLayer('stops', 'Stops', { parent_group_id: 'group' }),
];

function Harness({ initialSelection = [] as string[], onClosed = () => {}, onRename = vi.fn(), onRenameGroup = vi.fn() }) {
  const [open, setOpen] = useState(true);
  const [dragging, setDragging] = useState(false);
  const [selectedIds, setSelectedIds] = useState(new Set(initialSelection));
  const sensors = useSensors(useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }));
  return (
    <DndContext
      sensors={sensors}
      onDragStart={() => setDragging(true)}
      onDragCancel={() => setDragging(false)}
      onDragEnd={() => setDragging(false)}
    >
      <button type="button">Layers button</button>
      <span data-testid="dragging">{String(dragging)}</span>
      <LayerStackSheet
        open={open}
        onClose={() => { flushSync(() => setOpen(false)); onClosed(); }}
        returnFocus={() => screen.getByText('Layers button').focus()}
        isDragging={dragging}
      >
        <UnifiedStackPanel
          layers={LAYERS}
          selectedLayerId={null}
          onSelectLayer={vi.fn()}
          onToggleVisibility={vi.fn()}
          onReorder={vi.fn()}
          onOpacityChange={vi.fn()}
          onRemove={vi.fn()}
          onRename={onRename}
          onRenameGroup={onRenameGroup}
          onDuplicate={vi.fn()}
          onKeyboardReorder={vi.fn()}
          onAddDataClick={vi.fn()}
          onSettingsClick={vi.fn()}
          groupMeta={{ group: { expanded: true } }}
          selectedIds={selectedIds}
          isMultiSelectionActive={selectedIds.size > 0}
          selectableRowIds={LAYERS.map((l) => l.id)}
          onClearSelection={() => setSelectedIds(new Set())}
          onBulkVisibility={vi.fn()}
          onBulkOpacity={vi.fn()}
          onBulkGroup={vi.fn()}
          onBulkUngroup={vi.fn()}
          onBulkDelete={vi.fn()}
          onClose={() => setOpen(false)}
        />
      </LayerStackSheet>
    </DndContext>
  );
}

const row = (id: string) => document.getElementById(`stack-row-${id}`)!;

async function chooseFromMenu(user: UserEvent, trigger: string, item: string) {
  await user.click(screen.getByRole('button', { name: trigger }));
  await user.click(await screen.findByRole('menuitem', { name: item }));
  await waitFor(() => expect(screen.queryByRole('menu')).toBeNull());
}

/** The first Escape ends the mode and keeps the sheet; the second closes it. */
async function expectEscapeEndsModeFirst(user: UserEvent, modeEnded: () => void) {
  await user.keyboard('{Escape}');
  expect(screen.getByRole('dialog')).toBeInTheDocument();
  await waitFor(modeEnded);
  await user.keyboard('{Escape}');
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
}

describe('LayerStackSheet Escape', () => {
  it('ends keyboard reorder before it closes the sheet', async () => {
    const user = userEvent.setup();
    render(<Harness />);
    const grip = within(row('parks')).getByRole('button', { name: 'Drag to reorder Parks' });
    act(() => grip.focus());
    await user.keyboard('{Enter}');
    expect(grip).toHaveAttribute('aria-pressed', 'true');

    await expectEscapeEndsModeFirst(user, () => expect(grip).toHaveAttribute('aria-pressed', 'false'));
  });

  it('cancels a drag before it closes the sheet', async () => {
    const user = userEvent.setup();
    render(<Harness />);
    act(() => within(row('group')).getByRole('button', { name: 'Drag to reorder Transit' }).focus());
    await user.keyboard('{Enter}');
    expect(screen.getByTestId('dragging')).toHaveTextContent('true');
    // test-wait: dnd-kit attaches its keydown listener in a timeout after pickup
    await act(() => new Promise((resolve) => setTimeout(resolve, 0)));

    await expectEscapeEndsModeFirst(user, () => expect(screen.getByTestId('dragging')).toHaveTextContent('false'));
  });

  it.each([
    ['a layer delete', 'Layer options for Parks', 'Delete layer', 'Keep layer'],
    ['a move out of a group', 'Layer options for Stops', 'Move out of group', 'Keep in group'],
    ['a group delete', 'Group options for Transit', 'Delete group', 'Keep group'],
  ])('dismisses the confirmation for %s before it closes the sheet', async (_name, menu, item, keep) => {
    const user = userEvent.setup();
    render(<Harness />);
    await chooseFromMenu(user, menu, item);
    expect(screen.getByRole('button', { name: keep })).toBeInTheDocument();

    await expectEscapeEndsModeFirst(user, () => expect(screen.queryByRole('button', { name: keep })).toBeNull());
  });

  it('dismisses a confirmation while focus is on another control', async () => {
    const user = userEvent.setup();
    render(<Harness />);
    await chooseFromMenu(user, 'Layer options for Parks', 'Delete layer');
    act(() => within(row('roads')).getByRole('button', { name: 'Toggle visibility for Roads' }).focus());

    await expectEscapeEndsModeFirst(user, () => expect(screen.queryByRole('button', { name: 'Keep layer' })).toBeNull());
  });

  it('dismisses the bulk delete confirmation and keeps the selection it was for', async () => {
    const user = userEvent.setup();
    render(<Harness initialSelection={['parks', 'roads']} />);
    await user.click(screen.getByRole('button', { name: 'bulkActions.moreActionsAriaLabel' }));
    await user.click(await screen.findByRole('menuitem', { name: /delete/i }));
    expect(await screen.findByRole('alertdialog')).toBeInTheDocument();

    await user.keyboard('{Escape}');
    expect(screen.queryByRole('alertdialog')).toBeNull();
    expect(within(screen.getByRole('dialog')).getByRole('toolbar')).toBeInTheDocument();
  });

  it('clears a multi-selection before it closes the sheet, wherever focus is', async () => {
    const user = userEvent.setup();
    render(<Harness initialSelection={['parks', 'roads']} />);
    expect(screen.getByRole('dialog')).toHaveFocus();

    await expectEscapeEndsModeFirst(user, () => expect(screen.queryByRole('toolbar')).toBeNull());
  });

  it.each([
    ['a layer', 'Layer options for Parks', 'Rename layer', 'Layer name', 'Parks'],
    ['a group', 'Group options for Transit', 'Rename group', 'Group name', 'Transit'],
  ])('cancels renaming %s before it closes the sheet', async (_name, menu, item, field, original) => {
    const user = userEvent.setup();
    const onRename = vi.fn();
    const onRenameGroup = vi.fn();
    render(<Harness onRename={onRename} onRenameGroup={onRenameGroup} />);
    await chooseFromMenu(user, menu, item);
    await user.type(await screen.findByRole('textbox', { name: field }), 'x');

    await expectEscapeEndsModeFirst(user, () => {
      expect(screen.queryByRole('textbox', { name: field })).toBeNull();
      expect(screen.getByText(original)).toBeInTheDocument();
    });
    expect(onRename).not.toHaveBeenCalled();
    expect(onRenameGroup).not.toHaveBeenCalled();
  });

  it('clears the layer search before it closes the sheet', async () => {
    const user = userEvent.setup();
    render(<Harness />);
    const search = screen.getByRole('searchbox', { name: 'Filter layers by name' });
    await user.type(search, 'par');
    expect(row('roads')).toBeNull();

    await expectEscapeEndsModeFirst(user, () => expect(search).toHaveValue(''));
  });

  it('ends the search but keeps the selection when Escape is pressed on a row', async () => {
    const user = userEvent.setup();
    render(<Harness initialSelection={['parks', 'roads']} />);
    const search = screen.getByRole('searchbox', { name: 'Filter layers by name' });
    // By keyboard: a pointer press outside the rows would clear the selection.
    act(() => search.focus());
    await user.keyboard('par');
    expect(screen.getByRole('toolbar')).toBeInTheDocument();
    act(() => row('parks').focus());

    await user.keyboard('{Escape}');
    expect(search).toHaveValue('');
    expect(screen.getByRole('toolbar')).toBeInTheDocument();

    await expectEscapeEndsModeFirst(user, () => expect(screen.queryByRole('toolbar')).toBeNull());
  });

  it('leaves focus with whatever took it as the sheet closed', async () => {
    const user = userEvent.setup();
    render(<><Harness onClosed={() => screen.getByText('Opened next').focus()} /><button type="button">Opened next</button></>);

    await user.keyboard('{Escape}');

    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    // test-wait: Radix hands focus back in a timeout after the sheet unmounts
    await act(() => new Promise((resolve) => setTimeout(resolve, 0)));
    expect(screen.getByText('Opened next')).toHaveFocus();
  });

  it('closes on the first Escape with no mode active and returns focus', async () => {
    const user = userEvent.setup();
    render(<Harness />);

    await user.keyboard('{Escape}');

    await waitFor(() => expect(screen.getByText('Layers button')).toHaveFocus());
    expect(screen.queryByRole('dialog')).toBeNull();
  });
});
