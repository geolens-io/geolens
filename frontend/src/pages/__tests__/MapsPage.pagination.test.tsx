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

const page = (skip: number, total: number) => ({
  data: { total, maps: Array.from({ length: Math.max(0, Math.min(20, total - skip)) }, (_, i) => map(`${skip + i}`)) },
  isLoading: false,
  isFetching: false,
});
const shownOffset = () => useMaps.mock.lastCall![0].skip;

it('goes back to the last page that has maps once the one shown is empty', async () => {
  let total = 21;
  useMaps.mockImplementation(({ skip }: { skip: number }) => page(skip, total));
  const user = userEvent.setup();
  const { rerender } = render(<MapsPage />);
  await user.click(screen.getByRole('button', { name: /next/i }));
  expect(shownOffset()).toBe(20);

  total = 20;
  rerender(<MapsPage />);
  expect(shownOffset()).toBe(0);
});

it('leaves the page alone when a delete finishes after the dialog closed and the list changed', async () => {
  useMaps.mockImplementation(({ skip }: { skip: number }) => page(skip, 21));
  const user = userEvent.setup();
  render(<MapsPage />);
  await user.click(screen.getByRole('button', { name: /next/i }));
  await user.click(screen.getByRole('button', { name: /^Delete/ }));
  await user.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Delete' }));
  await user.keyboard('{Escape}');
  act(() => mutate.mock.calls[0][1].onSuccess());
  expect(shownOffset()).toBe(20);
});
