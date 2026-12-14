import { Route, Routes } from 'react-router';
import { render, screen, waitFor } from '@/test/test-utils';
import { useAuthStore } from '@/stores/auth-store';
import { ApiError } from '@/api/client';
import type { UserResponse } from '@/types/api';
import { MapViewerGate } from '../MapViewerGate';

const requests = vi.hoisted(() => ({
  getMapAccess: vi.fn(),
  getMap: vi.fn(),
  getTileTokensBatch: vi.fn(),
  page: vi.fn(),
  canvas: vi.fn(),
}));
vi.mock('@/api/maps', () => requests);
vi.mock('@/api/tiles', () => requests);
vi.mock('../PublicMapViewerPage', () => {
  requests.page();
  return new Promise(() => {});
});
vi.mock('@/components/viewer/ViewerMap', () => {
  requests.canvas();
  return new Promise(() => {});
});

function openMap() {
  useAuthStore.setState({ token: 'session', user: { id: 'reader', roles: ['viewer'] } as UserResponse });
  render(
    <Routes>
      <Route path="/maps/:id" element={<MapViewerGate />} />
    </Routes>,
    { route: '/maps/map-1' },
  );
}

describe('signed-in map viewer startup', () => {
  beforeEach(() => {
    requests.getMap.mockReset();
    requests.getMapAccess.mockReset();
    requests.getTileTokensBatch.mockReset().mockResolvedValue({ tokens: {} });
  });

  it('loads code during access, then details and one token batch even with code still pending', async () => {
    let grant: (access: unknown) => void = () => {};
    requests.getMapAccess.mockReturnValue(new Promise((resolve) => { grant = resolve; }));
    let load: (map: unknown) => void = () => {};
    requests.getMap.mockReturnValue(new Promise((resolve) => { load = resolve; }));
    openMap();
    await waitFor(() => expect(requests.page).toHaveBeenCalled());
    expect(requests.canvas).toHaveBeenCalled();
    expect(requests.getMap).not.toHaveBeenCalled();
    expect(requests.getTileTokensBatch).not.toHaveBeenCalled();
    grant({ can_view: true, can_edit: false });
    await waitFor(() => expect(requests.getMap).toHaveBeenCalledWith('map-1'));
    expect(requests.getTileTokensBatch).not.toHaveBeenCalled();
    load({ layers: [{ dataset_id: 'dataset-1' }, { dataset_id: 'dataset-1' }] });
    await waitFor(() => expect(requests.getTileTokensBatch).toHaveBeenCalledWith(['dataset-1'], undefined));
    expect(requests.getTileTokensBatch).toHaveBeenCalledTimes(1);
  });

  it('does not fetch details or tokens after access is revoked', async () => {
    requests.getMapAccess.mockRejectedValue(new ApiError('Not Found', 404));
    openMap();
    await screen.findByRole('heading', { name: /map not found/i });
    expect(requests.getMap).not.toHaveBeenCalled();
    expect(requests.getTileTokensBatch).not.toHaveBeenCalled();
  });
});
