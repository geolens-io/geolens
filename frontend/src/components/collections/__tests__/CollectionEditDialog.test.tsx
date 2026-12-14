import userEvent from '@testing-library/user-event';
import { render, screen, waitFor } from '@/test/test-utils';
import { updateCollection } from '@/api/collections';
import { CollectionEditDialog } from '../CollectionEditDialog';

vi.mock('@/api/collections', () => ({ updateCollection: vi.fn() }));

it('sends an explicit null when a description is erased and leaves the name alone', async () => {
  const user = userEvent.setup();
  const collection = {
    id: 'transit',
    name: 'Transit',
    description: 'Bus routes',
    created_by: null,
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
    dataset_count: 0,
  };
  vi.mocked(updateCollection).mockResolvedValue({ ...collection, description: null });
  const onOpenChange = vi.fn();
  render(<CollectionEditDialog open collection={collection} onOpenChange={onOpenChange} />);
  await user.clear(screen.getByLabelText('Description'));
  await user.click(screen.getByRole('button', { name: 'Save' }));
  await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
  expect(updateCollection).toHaveBeenCalledWith('transit', { description: null });
});
