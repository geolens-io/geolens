import { describe, it, expect, vi, beforeEach } from 'vitest';
import {
  addLayerToMapApi,
  bulkDeleteLayersApi,
  patchMapLayers,
  publishMap,
  removeLayerFromMapApi,
  setMapGroups,
  updateMap,
} from '../maps';
import { apiFetch, apiFetchHeader, apiFetchWithHeader, ApiError } from '../client';
import { adoptMapWriteVersion, mapWriteVersion, resetMapWriteVersions } from '@/lib/builder/map-write-version';

vi.mock('../client', async () => {
  const actual = await vi.importActual<typeof import('../client')>('../client');
  return { ...actual, apiFetch: vi.fn(), apiFetchHeader: vi.fn(), apiFetchWithHeader: vi.fn() };
});

const mockApiFetch = vi.mocked(apiFetch);
const mockApiFetchHeader = vi.mocked(apiFetchHeader);
const mockApiFetchWithHeader = vi.mocked(apiFetchWithHeader);
const READ = '2026-12-03T10:00:00.123456Z';
const AFTER = '2026-12-03T10:00:07.654321Z';

/** Builder map writes name the version the builder's edits are based on and keep the one each returns. */
describe('map writes expected_updated_at', () => {
  beforeEach(() => {
    resetMapWriteVersions();
    mockApiFetch.mockReset();
    mockApiFetchHeader.mockReset();
    mockApiFetchWithHeader.mockReset();
  });

  it('patchMapLayers sends the version in the body and keeps the returned one', async () => {
    adoptMapWriteVersion('map-1', READ);
    mockApiFetch.mockResolvedValue({ id: 'map-1', updated_at: AFTER, layers: [] });

    await patchMapLayers('map-1', { removed: ['layer-1'] });

    expect(mockApiFetch).toHaveBeenCalledWith('/maps/map-1/layers', {
      method: 'PATCH',
      body: JSON.stringify({ removed: ['layer-1'], expected_updated_at: READ }),
    });
    expect(mapWriteVersion('map-1')).toBe(AFTER);
  });

  it('patchMapLayers sends no version for a map the builder does not show', async () => {
    mockApiFetch.mockResolvedValue({ id: 'map-1', updated_at: AFTER, layers: [] });

    await patchMapLayers('map-1', { removed: ['layer-1'] });

    expect(mockApiFetch).toHaveBeenCalledWith('/maps/map-1/layers', {
      method: 'PATCH',
      body: JSON.stringify({ removed: ['layer-1'] }),
    });
  });

  it('addLayerToMapApi sends the version as a query parameter and keeps the header', async () => {
    adoptMapWriteVersion('map-1', READ);
    mockApiFetchWithHeader.mockResolvedValue({ body: { id: 'layer-2', paint: {} }, header: AFTER });

    const layer = await addLayerToMapApi('map-1', { dataset_id: 'ds-1' });

    expect(mockApiFetchWithHeader).toHaveBeenCalledWith(
      `/maps/map-1/layers?expected_updated_at=${encodeURIComponent(READ)}`,
      'X-GeoLens-Map-Updated-At',
      { method: 'POST', body: JSON.stringify({ dataset_id: 'ds-1' }) },
    );
    expect(layer.id).toBe('layer-2');
    expect(mapWriteVersion('map-1')).toBe(AFTER);
  });

  it('removeLayerFromMapApi sends the version and keeps the header the 204 carries', async () => {
    adoptMapWriteVersion('map-1', READ);
    mockApiFetchHeader.mockResolvedValue(AFTER);

    await removeLayerFromMapApi('map-1', 'layer-1');

    expect(mockApiFetchHeader).toHaveBeenCalledWith(
      `/maps/map-1/layers/layer-1?expected_updated_at=${encodeURIComponent(READ)}`,
      'X-GeoLens-Map-Updated-At',
      { method: 'DELETE' },
    );
    expect(mapWriteVersion('map-1')).toBe(AFTER);
  });

  it('removeLayerFromMapApi takes a layer already gone as removed, and the map as unchanged', async () => {
    adoptMapWriteVersion('map-1', READ);
    mockApiFetchHeader.mockRejectedValueOnce(new ApiError('Not found', 404, 'Some other wording'));
    mockApiFetch.mockResolvedValueOnce({ id: 'map-1', updated_at: AFTER });

    await expect(removeLayerFromMapApi('map-1', 'layer-1')).resolves.toBeUndefined();

    expect(mapWriteVersion('map-1')).toBe(READ);
  });

  it('removeLayerFromMapApi keeps a layer removed when the map read after a 404 fails for another reason', async () => {
    adoptMapWriteVersion('map-1', READ);
    mockApiFetchHeader.mockRejectedValueOnce(new ApiError('Layer not found', 404, 'Layer not found'));
    mockApiFetch.mockRejectedValueOnce(new ApiError('Service Unavailable', 503));

    await expect(removeLayerFromMapApi('map-1', 'layer-1')).resolves.toBeUndefined();
  });

  it('removeLayerFromMapApi still fails when the map is gone', async () => {
    mockApiFetchHeader.mockRejectedValueOnce(new ApiError('Map not found', 404, 'Map not found'));
    mockApiFetch.mockRejectedValueOnce(new ApiError('Map not found', 404, 'Map not found'));

    await expect(removeLayerFromMapApi('map-1', 'layer-1')).rejects.toThrow('Map not found');
  });

  it('bulkDeleteLayersApi sends the version in the body and keeps the returned one', async () => {
    adoptMapWriteVersion('map-1', READ);
    mockApiFetch.mockResolvedValue({ deleted: ['layer-1'], failed: [], updated_at: AFTER });

    await bulkDeleteLayersApi('map-1', ['layer-1']);

    expect(mockApiFetch).toHaveBeenCalledWith('/maps/map-1/layers/bulk-delete', {
      method: 'POST',
      body: JSON.stringify({ layer_ids: ['layer-1'], expected_updated_at: READ }),
    });
    expect(mapWriteVersion('map-1')).toBe(AFTER);
  });

  it.each([
    ['updateMap', () => updateMap('map-1', { name: 'Saved' }), '/maps/map-1', { name: 'Saved' }],
    ['publishMap', () => publishMap('map-1', 'public'), '/maps/map-1', { visibility: 'public' }],
    ['setMapGroups', () => setMapGroups('map-1', ['g-1']), '/maps/map-1/groups/', { group_ids: ['g-1'] }],
  ] as const)('%s sends the version and keeps the returned one', async (_name, call, path, body) => {
    adoptMapWriteVersion('map-1', READ);
    mockApiFetch.mockResolvedValue({ id: 'map-1', updated_at: AFTER });

    await call();

    expect(mockApiFetch).toHaveBeenCalledWith(path, {
      method: 'PUT',
      body: JSON.stringify({ ...body, expected_updated_at: READ }),
    });
    expect(mapWriteVersion('map-1')).toBe(AFTER);
  });

  it('a retry after a refused write names the same version, not a fresher one', async () => {
    adoptMapWriteVersion('map-1', READ);
    mockApiFetch.mockRejectedValueOnce(new Error('400'));
    mockApiFetch.mockResolvedValueOnce({ id: 'map-1', updated_at: AFTER, layers: [] });

    await expect(patchMapLayers('map-1', { removed: ['layer-1'] })).rejects.toThrow('400');
    expect(mapWriteVersion('map-1')).toBe(READ);
    await patchMapLayers('map-1', { removed: [] });

    expect(mockApiFetch).toHaveBeenLastCalledWith('/maps/map-1/layers', {
      method: 'PATCH',
      body: JSON.stringify({ removed: [], expected_updated_at: READ }),
    });
  });
});
