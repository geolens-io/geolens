import { toast } from 'sonner';
import { dismissMapWriteConflict, toastMapWriteConflict } from '../map-write-version';

vi.mock('sonner', () => ({ toast: { error: vi.fn(), dismiss: vi.fn() } }));

describe('toastMapWriteConflict', () => {
  it('stays until dismissed, since it reports a refused save', () => {
    toastMapWriteConflict('The map changed elsewhere.');

    expect(toast.error).toHaveBeenCalledWith(
      'The map changed elsewhere.',
      expect.objectContaining({ id: 'map-write-conflict', duration: Infinity }),
    );
  });

  it('can be dismissed by id', () => {
    dismissMapWriteConflict();

    expect(toast.dismiss).toHaveBeenCalledWith('map-write-conflict');
  });
});
