/**
 * Seed fixture for large-map perf tests.
 *
 * Creates a builder map with many layers via the REST API so Playwright perf
 * specs can measure first-paint, hover latency, and bulk-op throughput on a
 * realistic 50-layer stack.
 *
 * Usage:
 *   const { mapId, layerIds } = await createLargeBuilderMap(request, {
 *     name: 'Perf test map',
 *     layerCount: 50,
 *     datasetId: '<uuid>',
 *     authToken: '<jwt>',
 *   });
 *   // … run assertions …
 *   await deleteBuilderMap(request, mapId, authToken);
 */

import type { APIRequestContext } from '@playwright/test';

const BASE_URL = process.env.E2E_BASE_URL ?? 'http://localhost:8080';

export interface CreateLargeBuilderMapOptions {
  /** Display name for the new map. */
  name: string;
  /** Number of layers to add (each adds the same dataset as a separate layer). */
  layerCount: number;
  /** Dataset UUID to use for every layer. Must be pre-existing in the catalog. */
  datasetId: string;
  /**
   * Bearer token for the API calls, from `getAuthToken()` in the spec. The API
   * authenticates data requests with a bearer token, which the Playwright
   * `request` context does not carry on its own.
   */
  authToken: string;
}

export interface LargeBuilderMapResult {
  mapId: string;
  layerIds: string[];
}

interface MapCreateResponse {
  id: string;
}

interface LayerAddResponse {
  id: string;
}

/**
 * Create a builder map and populate it with `opts.layerCount` layers.
 *
 * The Playwright `request` APIRequestContext carries no bearer token, so pass
 * `opts.authToken` (from `getAuthToken()` in the spec) to authenticate.
 */
export async function createLargeBuilderMap(
  request: APIRequestContext,
  opts: CreateLargeBuilderMapOptions,
): Promise<LargeBuilderMapResult> {
  const authHeaders = {
    'Content-Type': 'application/json',
    Authorization: `Bearer ${opts.authToken}`,
  };

  // 1. Create the map
  const createRes = await request.post(`${BASE_URL}/api/maps/`, {
    data: {
      name: opts.name,
      description: `Auto-created by seed-large-builder-map fixture (layerCount=${opts.layerCount})`,
    },
    headers: authHeaders,
  });
  if (!createRes.ok()) {
    const body = await createRes.text();
    throw new Error(`createLargeBuilderMap: POST /api/maps/ failed (${createRes.status()}): ${body}`);
  }
  const mapData = (await createRes.json()) as MapCreateResponse;
  const mapId = mapData.id;

  const layerIds: string[] = [];
  try {
    // Sequential adds preserve order and avoid a burst of concurrent map writes.
    for (let i = 0; i < opts.layerCount; i++) {
      const layerRes = await request.post(`${BASE_URL}/api/maps/${mapId}/layers/`, {
        data: { dataset_id: opts.datasetId },
        headers: authHeaders,
      });
      if (!layerRes.ok()) {
        throw new Error(`seed-large-builder-map: layer ${i + 1}/${opts.layerCount} failed (${layerRes.status()})`);
      }
      const layer = (await layerRes.json()) as LayerAddResponse;
      layerIds.push(layer.id);
    }
    if (layerIds.some((id) => !id) || new Set(layerIds).size !== opts.layerCount) {
      throw new Error(`seed-large-builder-map: expected ${opts.layerCount} distinct layer IDs`);
    }
    return { mapId, layerIds };
  } catch (error) {
    await deleteBuilderMap(request, mapId, opts.authToken);
    throw error;
  }
}

/**
 * Delete a builder map created by `createLargeBuilderMap`.
 * Silently ignores 404 (already deleted).
 */
export async function deleteBuilderMap(
  request: APIRequestContext,
  mapId: string,
  authToken?: string,
): Promise<void> {
  const headers = authToken ? { Authorization: `Bearer ${authToken}` } : undefined;
  const res = await request.delete(`${BASE_URL}/api/maps/${mapId}`, { headers });
  if (!res.ok() && res.status() !== 404) {
    throw new Error(`seed-large-builder-map: DELETE /api/maps/${mapId} failed (${res.status()})`);
  }
}
