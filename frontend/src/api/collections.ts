import { apiFetch } from './client';
import type {
  CollectionResponse,
  CollectionListResponse,
  CollectionCreateRequest,
  CollectionUpdateRequest,
  DatasetListResponse,
} from '@/types/api';

export interface CollectionFilters {
  search?: string;
  sort_by?: 'name' | 'created_at' | 'updated_at';
  sort_dir?: 'asc' | 'desc';
}

export async function listCollections(
  params: CollectionFilters & { skip?: number; limit?: number } = {},
): Promise<CollectionListResponse> {
  const query = new URLSearchParams();
  if (params.skip !== undefined) query.set('skip', String(params.skip));
  if (params.limit !== undefined) query.set('limit', String(params.limit));
  if (params.search) query.set('search', params.search);
  if (params.sort_by) query.set('sort_by', params.sort_by);
  if (params.sort_dir) query.set('sort_dir', params.sort_dir);
  const qs = query.toString();
  return apiFetch<CollectionListResponse>(`/catalog/collections/${qs ? `?${qs}` : ''}`);
}

export async function getCollection(id: string): Promise<CollectionResponse> {
  return apiFetch<CollectionResponse>(`/catalog/collections/${encodeURIComponent(id)}`);
}

export async function createCollection(
  data: CollectionCreateRequest,
): Promise<CollectionResponse> {
  return apiFetch<CollectionResponse>('/catalog/collections/', {
    method: 'POST',
    body: JSON.stringify(data),
  });
}

export async function updateCollection(
  id: string,
  data: CollectionUpdateRequest,
): Promise<CollectionResponse> {
  return apiFetch<CollectionResponse>(`/catalog/collections/${encodeURIComponent(id)}`, {
    method: 'PATCH',
    body: JSON.stringify(data),
  });
}

export async function deleteCollection(id: string): Promise<void> {
  await apiFetch(`/catalog/collections/${encodeURIComponent(id)}`, {
    method: 'DELETE',
  });
}

export async function addDatasetsToCollection(
  collectionId: string,
  datasetIds: string[],
): Promise<{ added: number }> {
  return apiFetch<{ added: number }>(`/catalog/collections/${encodeURIComponent(collectionId)}/datasets/`, {
    method: 'POST',
    body: JSON.stringify({ dataset_ids: datasetIds }),
  });
}

export async function removeDatasetFromCollection(
  collectionId: string,
  datasetId: string,
): Promise<void> {
  await apiFetch(`/catalog/collections/${encodeURIComponent(collectionId)}/datasets/${encodeURIComponent(datasetId)}`, {
    method: 'DELETE',
  });
}

export async function getCollectionDatasets(
  collectionId: string,
  params: { skip?: number; limit?: number } = {},
): Promise<DatasetListResponse> {
  const query = new URLSearchParams();
  if (params.skip !== undefined) query.set('skip', String(params.skip));
  if (params.limit !== undefined) query.set('limit', String(params.limit));
  const qs = query.toString();
  return apiFetch<DatasetListResponse>(`/catalog/collections/${encodeURIComponent(collectionId)}/datasets/${qs ? `?${qs}` : ''}`);
}
