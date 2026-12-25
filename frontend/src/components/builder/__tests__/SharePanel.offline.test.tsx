import { onlineManager } from '@tanstack/react-query';
import userEvent from '@testing-library/user-event';
import { render, screen, waitFor, within } from '@/test/test-utils';
import { setMapGroups } from '@/api/maps';
import { ShareDialog } from '../SharePanel';

vi.mock('@/api/maps', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/maps')>()),
  getMapShareToken: vi.fn(async () => null),
  setMapGroups: vi.fn(),
}));
vi.mock('@/api/groups', () => ({ listMyGroups: vi.fn(async () => []) }));

afterEach(() => onlineManager.setOnline(true));

it('says a group save failed while offline, and can then be closed', async () => {
  vi.mocked(setMapGroups).mockRejectedValue(new TypeError('Failed to fetch'));
  const onOpenChange = vi.fn();
  const user = userEvent.setup();
  render(
    <ShareDialog mapId="map-1" visibility="restricted" groups={[{ id: 'g-1', name: 'Surveyors' }]} open onOpenChange={onOpenChange} />,
  );
  await user.click(await screen.findByRole('button', { name: 'Remove Surveyors' }));
  onlineManager.setOnline(false);
  await user.click(screen.getByRole('button', { name: 'Save groups' }));

  expect(await screen.findByRole('alert')).toHaveTextContent("Could not save groups");
  await waitFor(() => expect(screen.getByRole('button', { name: 'Save groups' })).toBeEnabled());
  await user.keyboard('{Escape}');
  const question = await screen.findByRole('alertdialog', { name: 'Close without saving who has access?' });
  await user.click(within(question).getByRole('button', { name: 'Discard changes' }));
  expect(onOpenChange).toHaveBeenCalledWith(false);
});
