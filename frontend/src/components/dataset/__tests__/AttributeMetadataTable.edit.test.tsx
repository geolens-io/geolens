import { beforeEach, describe, expect, it, vi } from 'vitest';
import userEvent from '@testing-library/user-event';
import { toast } from 'sonner';
import { act, fireEvent, render, screen } from '@/test/test-utils';
import { useAuthStore } from '@/stores/auth-store';
import type { UserResponse } from '@/types/api';
import { AttributeMetadataTable } from '../AttributeMetadataTable';

const mutateAsync = vi.fn();
const guard = { active: expect.any(Function), version: undefined };
let description: string | null;

vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }));
vi.mock('@/components/dataset/hooks/use-dataset', () => ({
  useAttributes: () => ({
    data: {
      attributes: [
        { id: 'a', field_name: 'depth', is_current: true, title: 'Depth', description, units: 'm' },
        { id: 'b', field_name: 'width', is_current: true, title: 'Width', description: 'Across', units: 'm' },
      ],
    },
  }),
  useUpdateAttribute: () => ({ mutateAsync }),
}));

beforeEach(() => {
  vi.clearAllMocks();
  mutateAsync.mockReset().mockResolvedValue({});
  description = null;
  useAuthStore.setState({ sessionEpoch: 0, user: null });
});

function delaySave() {
  let resolve!: () => void;
  let reject!: () => void;
  mutateAsync.mockReturnValueOnce(new Promise<void>((res, rej) => {
    resolve = res;
    reject = rej;
  }));
  return { resolve, reject };
}

const table = <AttributeMetadataTable datasetId="one" canEdit />;

describe('attribute metadata edits', () => {
  it.each([null, '  metres  ', 'First line\nSecond line'])(
    'preserves peer changes when leaving an untouched description starting at %j',
    async (original) => {
      description = original;
      const { rerender } = render(table);
      await userEvent.click(screen.getByRole('button', {
        name: original ? /metres|First line/ : 'Click to edit',
      }));
      expect(screen.getByRole('textbox')).toHaveFocus();
      description = 'Updated by peer';
      rerender(<AttributeMetadataTable datasetId="one" canEdit />);
      await userEvent.tab();
      expect(mutateAsync).not.toHaveBeenCalled();
      expect(screen.getByRole('button', { name: description })).toBeInTheDocument();
    },
  );

  it('skips reverted edits, whitespace around a title and cancelled edits', async () => {
    render(table);
    for (const keys of ['x{Backspace}{Enter}', ' {Enter}', 'x{Escape}']) {
      await userEvent.click(screen.getByRole('button', { name: 'Depth' }));
      await userEvent.keyboard(`{End}${keys}`);
    }
    expect(mutateAsync).not.toHaveBeenCalled();
    expect(screen.queryByRole('textbox')).not.toBeInTheDocument();
  });

  it('submits a real clear as null only once on Enter followed by blur', async () => {
    const save = delaySave();
    render(table);
    await userEvent.click(screen.getByRole('button', { name: 'Across' }));
    const input = screen.getByRole('textbox');
    await userEvent.clear(input);
    await userEvent.keyboard('{Enter}');
    fireEvent.blur(input);
    expect(mutateAsync).toHaveBeenCalledExactlyOnceWith({ guard, attributeId: 'b', data: { description: null } });
    await act(async () => save.resolve());
    expect(screen.queryByRole('textbox')).not.toBeInTheDocument();
  });

  it('keeps a refused description available for correction without retrying on focus loss', async () => {
    mutateAsync.mockRejectedValueOnce(new Error('refused'));
    render(table);
    await userEvent.click(screen.getByRole('button', { name: 'Across' }));
    const text = 'x'.repeat(2001);
    fireEvent.change(screen.getByRole('textbox'), { target: { value: text } });
    await userEvent.keyboard('{Enter}');
    const input = screen.getByRole('textbox', { name: /width.*Description/ });
    expect(input).toHaveValue(text);
    expect(input).toHaveAttribute('aria-invalid', 'true');
    expect(input).toHaveAttribute('aria-describedby', screen.getByRole('alert').id);
    await userEvent.click(input);
    await userEvent.tab();
    expect(mutateAsync).toHaveBeenCalledTimes(1);
    await userEvent.clear(input);
    await userEvent.type(input, ' Shorter {Enter}');
    expect(mutateAsync).toHaveBeenLastCalledWith({ guard, attributeId: 'b', data: { description: 'Shorter' } });
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it.each(['resolve', 'reject'] as const)(
    'keeps the next field focused and editable after a late %s',
    async (outcome) => {
      const save = delaySave();
      render(table);
      await userEvent.click(screen.getByRole('button', { name: 'Depth' }));
      await userEvent.keyboard('{End} below surface');
      await userEvent.click(screen.getByRole('button', { name: 'Across' }));
      await userEvent.keyboard('{End} channel');
      await act(async () => save[outcome]());
      expect(document.activeElement).toHaveValue('Across channel');
      expect(mutateAsync).toHaveBeenCalledExactlyOnceWith({
        guard, attributeId: 'a', data: { title: 'Depth below surface' },
      });
      if (outcome === 'reject') {
        expect(screen.getByRole('textbox', { name: /depth.*Title/ })).toHaveValue('Depth below surface');
      }
      await userEvent.tab();
      expect(mutateAsync).toHaveBeenCalledTimes(2);
      expect(mutateAsync).toHaveBeenLastCalledWith({
        guard, attributeId: 'b', data: { description: 'Across channel' },
      });
    },
  );

  it('preserves a newer draft in the same cell when the previous save completes', async () => {
    const save = delaySave();
    render(table);
    await userEvent.click(screen.getByRole('button', { name: 'Depth' }));
    await userEvent.keyboard('{End} below');
    await userEvent.tab();
    await userEvent.click(screen.queryByDisplayValue('Depth below') ?? screen.getByText('Depth below'));
    await userEvent.keyboard('{End} surface');
    await act(async () => save.resolve());
    expect(document.activeElement).toHaveValue('Depth below surface');
    await userEvent.tab();
    expect(mutateAsync).toHaveBeenCalledTimes(2);
    expect(mutateAsync).toHaveBeenLastCalledWith({
      guard, attributeId: 'a', data: { title: 'Depth below surface' },
    });
  });

  it.each(['resolve', 'reject'] as const)(
    'only treats a reopened pending title as saved after a successful reply (%s)',
    async (outcome) => {
      const save = delaySave();
      render(table);
      await userEvent.click(screen.getByRole('button', { name: 'Depth' }));
      await userEvent.keyboard('{End} below{Enter}');
      await userEvent.click(screen.getByRole('button', { name: 'Depth below' }));
      await userEvent.keyboard('{End}x');
      await act(async () => save[outcome]());
      expect(document.activeElement).toHaveValue('Depth belowx');
      await userEvent.keyboard('{Backspace}{Enter}');
      expect(mutateAsync).toHaveBeenCalledTimes(outcome === 'reject' ? 2 : 1);
      expect(mutateAsync).toHaveBeenLastCalledWith({
        guard, attributeId: 'a', data: { title: 'Depth below' },
      });
    },
  );

  it.each([
    { first: 'reject', reverse: false },
    { first: 'resolve', reverse: false },
    { first: 'reject', reverse: true },
    { first: 'resolve', reverse: true },
  ] as const)(
    'retries a corrected description only if both saves failed ($first first write, reverse replies $reverse)',
    async ({ first, reverse }) => {
      const earlier = delaySave();
      const later = delaySave();
      render(table);
      await userEvent.click(screen.getByRole('button', { name: 'Across' }));
      await userEvent.keyboard('{End} channel{Enter}');
      await userEvent.click(screen.getByRole('button', { name: 'Across channel' }));
      await userEvent.tab();
      expect(mutateAsync).toHaveBeenCalledTimes(1);
      await userEvent.click(screen.getByRole('button', { name: 'Across channel' }));
      await userEvent.keyboard('{End}x{Enter}');
      if (reverse) await act(async () => later.reject());
      await act(async () => earlier[first]());
      if (!reverse) await act(async () => later.reject());

      const input = screen.getByRole('textbox', { name: /width.*Description/ });
      expect(input).toHaveValue('Across channelx');
      expect(input).toHaveAttribute('aria-invalid', 'true');
      await userEvent.click(input);
      await userEvent.keyboard('{End}{Backspace}{Enter}');
      expect(mutateAsync).toHaveBeenCalledTimes(first === 'reject' ? 3 : 2);
      if (first === 'reject') {
        expect(mutateAsync).toHaveBeenLastCalledWith({
          guard, attributeId: 'b', data: { description: 'Across channel' },
        });
      }
    },
  );

  it.each(['resolve', 'reject'] as const)(
    'skips a correction back to the last confirmed title when the first reply arrives last (second save %s)',
    async (second) => {
      const firstSave = delaySave();
      const secondSave = delaySave();
      const thirdSave = delaySave();
      render(table);
      for (const title of ['Depth', 'Depthx', 'Depthxx']) {
        await userEvent.click(screen.getByRole('button', { name: title }));
        await userEvent.keyboard('{End}x{Enter}');
      }
      await act(async () => thirdSave.reject());
      await act(async () => secondSave[second]());
      await act(async () => firstSave.resolve());
      await userEvent.click(screen.getByRole('textbox', { name: /depth.*Title/ }));
      await userEvent.keyboard(second === 'resolve' ? '{End}{Backspace}{Enter}' : '{End}{Backspace>2/}{Enter}');
      expect(mutateAsync).toHaveBeenCalledTimes(3);
      expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    },
  );

  it('allows an explicit retry if the user reopened the pending value before refusal', async () => {
    const save = delaySave();
    render(table);
    await userEvent.click(screen.getByRole('button', { name: 'Depth' }));
    await userEvent.keyboard('{End} below{Enter}');
    await userEvent.click(screen.getByRole('button', { name: 'Depth below' }));
    const input = screen.getByRole('textbox');
    await act(async () => save.reject());
    expect(input).toHaveFocus();
    expect(input).toHaveAttribute('aria-invalid', 'true');
    await userEvent.keyboard('{Enter}');
    expect(mutateAsync).toHaveBeenCalledTimes(2);
    expect(mutateAsync).toHaveBeenLastCalledWith({
      guard, attributeId: 'a', data: { title: 'Depth below' },
    });
  });

  it.each(['tab', 'dataset', 'session', 'user'])(
    'reports a refusal after leaving Structure only on the same dataset and account (%s change)',
    async (change) => {
      const previousUrl = window.location.href;
      try {
        window.history.replaceState({}, '', '/datasets/one?tab=structure');
        useAuthStore.setState({ user: { id: 'editor' } as UserResponse });
        const save = delaySave();
        const { unmount } = render(table);
        await userEvent.click(screen.getByRole('button', { name: 'Depth' }));
        await userEvent.keyboard('{End} below{Enter}');
        unmount();
        const nextId = change === 'dataset' ? 'two' : 'one';
        window.history.replaceState({}, '', `/datasets/${nextId}?tab=overview`);
        if (change === 'session') useAuthStore.setState({ sessionEpoch: 1 });
        if (change === 'user') useAuthStore.setState({ user: { id: 'other' } as UserResponse });
        await act(async () => save.reject());
        if (change === 'tab') {
          expect(toast.error).toHaveBeenCalledExactlyOnceWith(expect.any(String), {
            description: 'depth Title',
          });
        } else {
          expect(toast.error).not.toHaveBeenCalled();
        }
      } finally {
        window.history.replaceState({}, '', previousUrl);
      }
    },
  );

  it.each(['dataset', 'session', 'user', 'permissions'])(
    'isolates drafts and late replies across a change of %s',
    async (change) => {
      const save = delaySave();
      const { rerender } = render(table);
      await userEvent.click(screen.getByRole('button', { name: 'Depth' }));
      await userEvent.keyboard('one');
      await userEvent.click(screen.getByRole('button', { name: 'Across' }));
      await userEvent.keyboard('two');
      if (change === 'dataset') rerender(<AttributeMetadataTable datasetId="two" canEdit />);
      if (change === 'session') act(() => useAuthStore.setState({ sessionEpoch: 1 }));
      if (change === 'user') act(() => useAuthStore.setState({ user: { id: 'other' } as UserResponse }));
      if (change === 'permissions') rerender(<AttributeMetadataTable datasetId="one" canEdit={false} />);
      expect(screen.queryByRole('textbox')).not.toBeInTheDocument();
      rerender(table);
      await userEvent.click(screen.getByRole('button', { name: 'Depth' }));
      await userEvent.keyboard('{End} new');
      await act(async () => save.reject());
      expect(document.activeElement).toHaveValue('Depth new');
      expect(screen.queryByRole('alert')).not.toBeInTheDocument();
      expect(toast.error).not.toHaveBeenCalled();
      expect(mutateAsync).toHaveBeenCalledTimes(1);
    },
  );
});
