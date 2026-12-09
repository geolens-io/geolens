import { renderHook } from '@testing-library/react';
import { toast } from 'sonner';
import { useDismissMapWriteConflict } from '../use-dismiss-map-write-conflict';

vi.mock('sonner', () => ({ toast: { error: vi.fn(), dismiss: vi.fn() } }));

describe('useDismissMapWriteConflict', () => {
  beforeEach(() => vi.mocked(toast.dismiss).mockClear());

  it('dismisses the conflict toast on unmount', () => {
    const { unmount } = renderHook(() => useDismissMapWriteConflict('map-1'));
    expect(toast.dismiss).not.toHaveBeenCalled();

    unmount();

    expect(toast.dismiss).toHaveBeenCalledWith('map-write-conflict');
  });

  it('dismisses it when the map id changes', () => {
    const { rerender } = renderHook(({ id }) => useDismissMapWriteConflict(id), {
      initialProps: { id: 'map-1' },
    });

    rerender({ id: 'map-2' });

    expect(toast.dismiss).toHaveBeenCalledWith('map-write-conflict');
  });
});
