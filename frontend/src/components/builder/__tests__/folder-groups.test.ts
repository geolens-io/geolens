import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
  hydrateFolderGroupLayers,
  prepareLayersForPersistence,
  pruneEmptyFolderGroups,
  readFolderExpansion,
  writeFolderExpansion,
  resolveDropGroupMembership,
  type GroupedLayer,
} from '../folder-groups';
import { storageKeys } from '@/lib/storage';
import type { MapLayerResponse, StyleConfig } from '@/types/api';

function makeLayer(overrides: Partial<MapLayerResponse> = {}): MapLayerResponse {
  return {
    id: overrides.id ?? 'layer-1',
    dataset_id: overrides.dataset_id ?? 'dataset-1',
    dataset_name: overrides.dataset_name ?? 'Dataset',
    dataset_geometry_type: overrides.dataset_geometry_type ?? 'POINT',
    dataset_table_name: overrides.dataset_table_name ?? 'dataset_table',
    dataset_extent_bbox: overrides.dataset_extent_bbox ?? null,
    dataset_column_info: overrides.dataset_column_info ?? null,
    dataset_feature_count: overrides.dataset_feature_count ?? null,
    dataset_sample_values: overrides.dataset_sample_values ?? null,
    display_name: overrides.display_name ?? null,
    sort_order: overrides.sort_order ?? 0,
    visible: overrides.visible ?? true,
    opacity: overrides.opacity ?? 1,
    paint: overrides.paint ?? {},
    layout: overrides.layout ?? {},
    filter: overrides.filter ?? null,
    label_config: overrides.label_config ?? null,
    popup_config: overrides.popup_config ?? null,
    style_config: overrides.style_config ?? null,
    layer_type: overrides.layer_type ?? 'vector_geolens',
    dataset_record_type: overrides.dataset_record_type ?? 'vector_dataset',
    show_in_legend: overrides.show_in_legend ?? true,
    is_3d: overrides.is_3d ?? false,
    is_dem: overrides.is_dem ?? false,
    dem_vertical_units: overrides.dem_vertical_units ?? null,
  };
}

describe('folder group persistence helpers', () => {
  it('hydrates persisted child metadata into a virtual folder row and parent_group_id children', () => {
    const child = makeLayer({
      id: 'child-1',
      display_name: 'Peaks',
      style_config: {
        builder: {
          folderGroupId: 'group-1',
          folderGroupName: 'Field layers',
          folderGroupExpanded: false,
        },
      } as StyleConfig,
    });

    const hydrated = hydrateFolderGroupLayers([child]);

    expect(hydrated.groupMeta).toEqual({ 'group-1': { expanded: false } });
    expect(hydrated.layers).toHaveLength(2);
    expect(hydrated.layers[0]).toMatchObject({
      id: 'group-1',
      display_name: 'Field layers',
      layer_type: 'group:folder',
    });
    expect((hydrated.layers[1] as GroupedLayer).parent_group_id).toBe('group-1');
  });

  it('persists virtual folder membership on real child layers and omits group rows', () => {
    const group = {
      ...makeLayer({ id: 'group-1', display_name: 'Field layers' }),
      layer_type: 'group:folder',
    } as unknown as MapLayerResponse;
    const groupedChild = {
      ...makeLayer({
        id: 'child-1',
        sort_order: 1,
        style_config: { builder: { outlineColor: '#111111' } } as StyleConfig,
      }),
      parent_group_id: 'group-1',
    } as GroupedLayer as MapLayerResponse;
    const loose = makeLayer({
      id: 'loose-1',
      sort_order: 2,
      style_config: {
        builder: {
          folderGroupId: 'stale-group',
          folderGroupName: 'Stale',
          outlineWidth: 2,
        },
      } as StyleConfig,
    });

    const persisted = prepareLayersForPersistence([group, groupedChild, loose]);

    expect(persisted.map((layer) => layer.id)).toEqual(['child-1', 'loose-1']);
    expect(persisted[0].sort_order).toBe(0);
    expect(persisted[0].style_config?.builder).toEqual({
      outlineColor: '#111111',
      folderGroupId: 'group-1',
      folderGroupName: 'Field layers',
    });
    expect(persisted[1].style_config?.builder).toEqual({ outlineWidth: 2 });
  });

  it('keeps the stored open state of a renamed folder, and drops it from a layer moved to another folder', () => {
    const stored = { folderGroupId: 'group-1', folderGroupName: 'Old name', folderGroupExpanded: false };
    const folder = (id: string, name: string) =>
      ({ ...makeLayer({ id, display_name: name }), layer_type: 'group:folder' }) as unknown as MapLayerResponse;
    const childOf = (id: string, parent: string) =>
      ({
        ...makeLayer({ id, style_config: { builder: stored } as StyleConfig }),
        parent_group_id: parent,
      }) as GroupedLayer as MapLayerResponse;

    const [renamed, moved] = prepareLayersForPersistence([
      folder('group-1', 'New name'),
      childOf('stays', 'group-1'),
      folder('group-2', 'Other'),
      childOf('moved', 'group-2'),
    ]);

    expect(renamed.style_config?.builder).toEqual({ ...stored, folderGroupName: 'New name' });
    expect(moved.style_config?.builder).toEqual({ folderGroupId: 'group-2', folderGroupName: 'Other' });
  });

  it("gives a layer without a marker its folder's stored state, and leaves the other markers alone", () => {
    const folder = { ...makeLayer({ id: 'group-1', display_name: 'Roads' }), layer_type: 'group:folder' };
    const child = (id: string, marker?: Record<string, unknown>) => ({
      ...makeLayer({ id, style_config: marker ? ({ builder: marker } as StyleConfig) : null }),
      parent_group_id: 'group-1',
    });
    const marker = { folderGroupId: 'group-1', folderGroupName: 'Roads' };

    const persisted = prepareLayersForPersistence([
      folder,
      child('new'),
      child('closed', { ...marker, folderGroupExpanded: false }),
      child('open', { ...marker, folderGroupExpanded: true }),
      child('unset', marker),
    ] as unknown as MapLayerResponse[]);

    expect(persisted.map((layer) => layer.style_config?.builder)).toEqual([
      { ...marker, folderGroupExpanded: false },
      { ...marker, folderGroupExpanded: false },
      { ...marker, folderGroupExpanded: true },
      marker,
    ]);
    expect(hydrateFolderGroupLayers(persisted).groupMeta).toEqual({ 'group-1': { expanded: false } });
  });
});

describe('folder expansion in the browser', () => {
  beforeEach(() => localStorage.clear());

  it('keeps one map apart from another and a second write apart from the first', () => {
    writeFolderExpansion('map-1', 'group-1', false);
    writeFolderExpansion('map-1', 'group-2', true);
    writeFolderExpansion('map-2', 'group-1', true);

    expect(readFolderExpansion('map-1')).toEqual({
      'group-1': { expanded: false },
      'group-2': { expanded: true },
    });
    expect(readFolderExpansion('map-2')).toEqual({ 'group-1': { expanded: true } });
  });

  it.each(['{', 'null', '3', '{"group-1":"no"}'])('reads %s as no choice', (value) => {
    localStorage.setItem(storageKeys.folderExpansion('map-1'), value);
    expect(readFolderExpansion('map-1')).toEqual({});
  });

  it('does nothing when storage is refused', () => {
    const denied = () => { throw new Error('denied'); };
    const get = vi.spyOn(Storage.prototype, 'getItem').mockImplementation(denied);
    const set = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(denied);
    try {
      writeFolderExpansion('map-1', 'group-1', false);
      expect(readFolderExpansion('map-1')).toEqual({});
    } finally {
      get.mockRestore();
      set.mockRestore();
    }
  });
});

// Group identity is persisted only on children, so a childless group
// row cannot survive save+reload — it must be pruned the moment it empties.
describe('pruneEmptyFolderGroups', () => {
  const groupRow = (id: string, name = 'Group') =>
    ({
      ...makeLayer({ id, display_name: name }),
      layer_type: 'group:folder',
    }) as unknown as MapLayerResponse;
  const childOf = (id: string, groupId: string) =>
    ({ ...makeLayer({ id }), parent_group_id: groupId }) as unknown as MapLayerResponse;

  it('prunes a group row with no children', () => {
    const layers = [groupRow('group-1'), makeLayer({ id: 'loose-1' })];

    const pruned = pruneEmptyFolderGroups(layers);

    expect(pruned.map((l) => l.id)).toEqual(['loose-1']);
  });

  it('keeps group rows that still have children and prunes only the empty one', () => {
    const layers = [
      groupRow('group-1'),
      childOf('child-1', 'group-1'),
      groupRow('group-2'),
      makeLayer({ id: 'loose-1' }),
    ];

    const pruned = pruneEmptyFolderGroups(layers);

    expect(pruned.map((l) => l.id)).toEqual(['group-1', 'child-1', 'loose-1']);
  });

  it('returns the input array identity when there is nothing to prune', () => {
    const layers = [groupRow('group-1'), childOf('child-1', 'group-1'), makeLayer({ id: 'loose-1' })];

    expect(pruneEmptyFolderGroups(layers)).toBe(layers);
  });

  it('never touches non-folder rows even when they have no children pointing at them', () => {
    const basemapish = {
      ...makeLayer({ id: 'row-1' }),
      layer_type: 'group:basemap',
    } as unknown as MapLayerResponse;

    const pruned = pruneEmptyFolderGroups([basemapish, makeLayer({ id: 'loose-1' })]);

    expect(pruned.map((l) => l.id)).toEqual(['row-1', 'loose-1']);
  });
});

// Membership rule for intra-stack drag drops — childrenByGroup
// renders by parent_group_id, not array position, so handleDragEnd must derive
// the target membership from the drop target instead of doing a bare arrayMove.
describe('resolveDropGroupMembership', () => {
  const groupRow = {
    ...makeLayer({ id: 'group-1', display_name: 'Group' }),
    layer_type: 'group:folder',
  } as unknown as MapLayerResponse;
  const childOfGroup = {
    ...makeLayer({ id: 'child-1' }),
    parent_group_id: 'group-1',
  } as unknown as MapLayerResponse;
  const childOfOther = {
    ...makeLayer({ id: 'child-2' }),
    parent_group_id: 'group-2',
  } as unknown as MapLayerResponse;
  const loose = makeLayer({ id: 'loose-1' });

  it('a grouped child dropped onto a loose row leaves its group', () => {
    expect(resolveDropGroupMembership(childOfGroup, loose)).toBeNull();
  });

  it('a loose layer dropped onto a group child adopts that group', () => {
    expect(resolveDropGroupMembership(loose, childOfGroup)).toBe('group-1');
  });

  it('a grouped child dropped onto another group\'s child adopts the new group', () => {
    expect(resolveDropGroupMembership(childOfGroup, childOfOther)).toBe('group-2');
  });

  it('dropping onto a group header row keeps the dragged row\'s membership', () => {
    expect(resolveDropGroupMembership(childOfGroup, groupRow)).toBe('group-1');
    expect(resolveDropGroupMembership(loose, groupRow)).toBeNull();
  });

  it('a loose layer dropped onto another loose row stays loose', () => {
    expect(resolveDropGroupMembership(loose, makeLayer({ id: 'loose-2' }))).toBeNull();
  });
});
