import { renderHook } from '@testing-library/react';
import { toast } from 'sonner';
import { resetMapWriteVersions, toastMapWriteConflict } from '../map-write-version';
import { useDismissMapWriteConflict } from '../use-dismiss-map-write-conflict';

vi.mock('sonner', () => ({ toast: { error: vi.fn(), dismiss: vi.fn() } }));

describe('useDismissMapWriteConflict', () => {
  beforeEach(() => {
    vi.mocked(toast.dismiss).mockClear();
    vi.mocked(toast.error).mockClear();
    resetMapWriteVersions();
  });

  /** Whether a conflict raised for `mapId` reaches the screen. */
  function shows(mapId: string) {
    vi.mocked(toast.error).mockClear();
    toastMapWriteConflict('changed', mapId);
    return vi.mocked(toast.error).mock.calls.length === 1;
  }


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

  it('registers the open map, follows a switch, and clears on unmount', () => {
    const { rerender, unmount } = renderHook(({ id }) => useDismissMapWriteConflict(id), {
      initialProps: { id: 'map-a' },
    });
    expect([shows('map-a'), shows('map-b')]).toEqual([true, false]);

    rerender({ id: 'map-b' });
    expect([shows('map-a'), shows('map-b')]).toEqual([false, true]);

    unmount();
    expect([shows('map-a'), shows('map-b')]).toEqual([false, false]);
  });
});
