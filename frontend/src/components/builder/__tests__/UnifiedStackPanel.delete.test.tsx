import userEvent from '@testing-library/user-event';
import { fireEvent, render, screen } from '@/test/test-utils';
import type { WidgetInstance } from '@/components/widgets/contract';
import type { MapLayerResponse } from '@/types/api';
import { UnifiedStackPanel } from '../UnifiedStackPanel';

function layer(id: string, overrides: Record<string, unknown> = {}) {
  return {
    id,
    dataset_id: `dataset-${id}`,
    dataset_name: id,
    dataset_geometry_type: 'POINT',
    dataset_record_type: 'vector_dataset',
    dataset_table_name: id,
    display_name: null,
    sort_order: 0,
    visible: true,
    opacity: 1,
    paint: {},
    layout: {},
    ...overrides,
  } as unknown as MapLayerResponse;
}

const folder = layer('folder', { layer_type: 'group:folder', display_name: 'Folder' });
const trees = layer('trees', { parent_group_id: 'folder', sort_order: 1 });
const roads = layer('roads', { parent_group_id: 'folder', sort_order: 2 });
const parks = layer('parks', { sort_order: 3 });

const widget = (id: string, layerId?: string): WidgetInstance => ({
  id,
  type: layerId ? 'indicator' : 'markdown',
  v: 1,
  layer_id: layerId,
  config: {},
});
const widgets = [widget('a', 'trees'), widget('b', 'trees'), widget('c', 'roads'), widget('d')];

function renderPanel(overrides: Partial<React.ComponentProps<typeof UnifiedStackPanel>> = {}) {
  const noop = () => {};
  render(
    <UnifiedStackPanel
      layers={[folder, trees, roads, parks]}
      selectedLayerId={null}
      groupMeta={{ folder: { expanded: true } }}
      dashboardWidgets={widgets}
      onSelectLayer={noop}
      onToggleVisibility={noop}
      onReorder={noop}
      onOpacityChange={noop}
      onRemove={noop}
      onRename={noop}
      onDuplicate={noop}
      onAddDataClick={noop}
      onSettingsClick={noop}
      onBulkVisibility={noop}
      onBulkOpacity={noop}
      onBulkGroup={noop}
      onBulkUngroup={noop}
      onBulkDelete={noop}
      {...overrides}
    />,
  );
}

/** Opens the delete question from a row's menu and returns its text. */
async function ask(rowId: string, item: string) {
  const row = document.querySelector<HTMLElement>(`[data-row-id="${rowId}"] [aria-haspopup="menu"]`);
  fireEvent.pointerDown(row!, { button: 0, ctrlKey: false });
  fireEvent.click(await screen.findByRole('menuitem', { name: item }));
  return (await screen.findByRole('alert')).textContent;
}

describe('the delete question names the dashboard widgets that go with it', () => {
  it('for a layer', async () => {
    renderPanel();
    expect(await ask('trees', 'Delete layer')).toBe(
      'Delete "trees"? This cannot be undone. This also deletes 2 dashboard widgets.',
    );
  });

  it('not for a layer no widget reads', async () => {
    renderPanel();
    expect(await ask('parks', 'Delete layer')).toBe('Delete "parks"? This cannot be undone.');
  });

  it('for a group with its layers', async () => {
    renderPanel();
    expect(await ask('folder', 'Delete group')).toBe(
      'Delete this group and all its layers? This also deletes 3 dashboard widgets.',
    );
  });

  it('for several selected layers', async () => {
    renderPanel({ selectedIds: new Set(['roads', 'parks']), isMultiSelectionActive: true });
    await userEvent.click(screen.getByRole('button', { name: /more|actions/i }));
    await userEvent.click(await screen.findByRole('menuitem', { name: /delete/i }));
    expect(screen.getByRole('alertdialog')).toHaveAccessibleName(
      'Delete 2 layers? This cannot be undone. This also deletes 1 dashboard widget.',
    );
  });
});
