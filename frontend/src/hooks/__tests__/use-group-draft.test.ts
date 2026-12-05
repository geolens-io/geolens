import { act, renderHook } from '@testing-library/react';
import { useGroupDraft } from '@/hooks/use-group-draft';

const A = { id: 'g-a', name: 'A' };
const B = { id: 'g-b', name: 'B' };
const C = { id: 'g-c', name: 'C' };

describe('useGroupDraft', () => {
  it("applies the user's edits to the list a refetch brings", () => {
    const { result, rerender } = renderHook(({ current }) => useGroupDraft(current), {
      initialProps: { current: [A, B] },
    });
    act(() => result.current.edit([A, B, C]));

    // Another editor revoked B meanwhile.
    rerender({ current: [A] });

    expect(result.current.selected).toEqual([A, C]);
    expect(result.current.dirty).toBe(true);
  });

  it('keeps a removal the user made when a refetch adds another group', () => {
    const { result, rerender } = renderHook(({ current }) => useGroupDraft(current), {
      initialProps: { current: [A, B] },
    });
    act(() => result.current.edit([A]));

    rerender({ current: [A, B, C] });

    expect(result.current.selected).toEqual([A, C]);
  });

  it('is clean once a refetch shows what the user picked', () => {
    const { result, rerender } = renderHook(({ current }) => useGroupDraft(current), {
      initialProps: { current: [A] },
    });
    act(() => result.current.edit([A, B]));

    rerender({ current: [A, B] });

    expect(result.current.dirty).toBe(false);
  });
});
