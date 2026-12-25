import { act, render, screen, within } from '@/test/test-utils';
import userEvent from '@testing-library/user-event';
import { MapsPage } from '../MapsPage';

const { useMaps, mutate } = vi.hoisted(() => ({ useMaps: vi.fn(), mutate: vi.fn() }));
vi.mock('@/hooks/use-permissions', () => ({ usePermissions: () => ({ can: () => true }) }));
vi.mock('@/stores/auth-store', () => ({
  useAuthStore: (selector: (value: unknown) => unknown) => selector({ user: { id: 'u1', username: 'sample', roles: ['admin'] } }),
}));
vi.mock('@/hooks/use-maps', () => ({
  useMaps,
  useDeleteMap: () => ({ mutate, isPending: false }),
  useMapStories: () => ({ data: undefined }),
}));
vi.mock('@/components/maps/hooks/use-map-thumbnail', () => ({ useMapThumbnail: () => null }));
vi.mock('@/components/maps/MapCreateDialog', () => ({ MapCreateDialog: () => null }));

const map = (id: string) => ({
  id, name: `Map ${id}`, visibility: 'private', layer_count: 0, created_by: 'u1', created_by_username: 'sample',
  created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z',
});

it('goes back a page after deleting the only map on the last one', async () => {
  useMaps.mockImplementation(({ skip }: { skip: number }) => ({
    data: { total: 21, maps: skip === 0 ? Array.from({ length: 20 }, (_, i) => map(`${i}`)) : [map('last')] },
    isLoading: false,
  }));
  const user = userEvent.setup();
  render(<MapsPage />);
  await user.click(screen.getByRole('button', { name: /next/i }));
  expect(useMaps).toHaveBeenLastCalledWith(expect.objectContaining({ skip: 20 }), expect.anything());

  await user.click(screen.getByRole('button', { name: /^Delete/ }));
  await user.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Delete' }));
  act(() => mutate.mock.calls[0][1].onSuccess());

  expect(useMaps).toHaveBeenLastCalledWith(expect.objectContaining({ skip: 0 }), expect.anything());
});
