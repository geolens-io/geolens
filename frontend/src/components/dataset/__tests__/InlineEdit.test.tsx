import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { InlineEdit } from '@/components/dataset/InlineEdit';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: { defaultValue?: string }) => opts?.defaultValue ?? key,
  }),
}));

vi.mock('sonner', () => ({
  toast: { error: vi.fn(), success: vi.fn(), warning: vi.fn() },
}));

import { toast } from 'sonner';

describe('InlineEdit (BUG-040)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('keeps the typed text with the reason when a save fails', async () => {
    const onSave = vi.fn().mockRejectedValue(new Error('save failed'));

    const { container } = render(
      <InlineEdit value="original" onSave={onSave} canEdit />,
    );

    // Enter edit mode
    const displayEl = container.querySelector('[role="button"]') as HTMLElement;
    fireEvent.click(displayEl);

    const input = container.querySelector('input') as HTMLInputElement;
    const typed = 'new value';
    fireEvent.change(input, { target: { value: typed } });

    // Trigger save via Enter key (non-multiline)
    fireEvent.keyDown(input, { key: 'Enter' });

    await waitFor(() => {
      expect(container.querySelector('[role="alert"]')).toHaveTextContent('dataset:inline.saveFailed');
    });
    expect(input).toBeInTheDocument();
    expect(input).toHaveValue(typed);
    expect(toast.error).not.toHaveBeenCalled();
  });

  it('keeps the typed text with the reason when a save on blur fails', async () => {
    const onSave = vi.fn().mockRejectedValue(new Error('network error'));

    const { container } = render(
      <InlineEdit value="original" onSave={onSave} canEdit />,
    );

    // Enter edit mode
    const displayEl = container.querySelector('[role="button"]') as HTMLElement;
    fireEvent.click(displayEl);

    const input = container.querySelector('input') as HTMLInputElement;
    const typed = 'changed value';
    fireEvent.change(input, { target: { value: typed } });

    // Trigger save via blur
    fireEvent.blur(input);

    await waitFor(() => {
      expect(container.querySelector('[role="alert"]')).toHaveTextContent('dataset:inline.saveFailed');
    });
    expect(input).toBeInTheDocument();
    expect(input).toHaveValue(typed);
    expect(toast.error).not.toHaveBeenCalled();
  });

  it('announces the same reason again after a second failed save', async () => {
    const onSave = vi.fn().mockRejectedValue(new Error('save failed'));
    render(<InlineEdit value="original" onSave={onSave} initialEditing />);
    const input = screen.getByRole('textbox');
    fireEvent.change(input, { target: { value: 'typed' } });
    fireEvent.keyDown(input, { key: 'Enter' });
    const first = await screen.findByRole('alert');
    fireEvent.keyDown(input, { key: 'Enter' });
    await waitFor(() => expect(first).not.toBeInTheDocument());
    expect(screen.getByRole('alert')).toHaveTextContent('dataset:inline.saveFailed');
  });

  it('no longer counts a held text as unsaved once the user may not edit', async () => {
    const onUnsavedChange = vi.fn();
    const props = { value: 'original', onSave: vi.fn().mockRejectedValue(new Error('x')), onUnsavedChange, initialEditing: true };
    const { rerender } = render(<InlineEdit {...props} />);
    const input = screen.getByRole('textbox');
    fireEvent.change(input, { target: { value: 'typed' } });
    fireEvent.keyDown(input, { key: 'Enter' });
    await waitFor(() => expect(onUnsavedChange).toHaveBeenLastCalledWith(true));
    rerender(<InlineEdit {...props} canEdit={false} />);
    expect(onUnsavedChange).toHaveBeenLastCalledWith(false);
  });

  it('says nothing about a refused text when the user leaves the page, which asked first', async () => {
    const onSave = vi.fn().mockRejectedValue(new Error('save failed'));
    const { unmount } = render(<InlineEdit value="original" onSave={onSave} initialEditing />);
    const input = screen.getByRole('textbox');
    fireEvent.change(input, { target: { value: 'typed' } });
    fireEvent.keyDown(input, { key: 'Enter' });
    await screen.findByRole('alert');
    const path = window.location.pathname;
    window.history.pushState({}, '', '/elsewhere');
    unmount();
    window.history.replaceState({}, '', path);
    expect(toast.error).not.toHaveBeenCalled();
  });

  it('does NOT call toast when onSave succeeds', async () => {
    const onSave = vi.fn().mockResolvedValue(undefined);

    const { container } = render(
      <InlineEdit value="original" onSave={onSave} canEdit />,
    );

    const displayEl = container.querySelector('[role="button"]') as HTMLElement;
    fireEvent.click(displayEl);

    const input = container.querySelector('input') as HTMLInputElement;
    fireEvent.change(input, { target: { value: 'new value' } });
    fireEvent.keyDown(input, { key: 'Enter' });

    await waitFor(() => {
      // no input means editing exited
      expect(container.querySelector('input')).toBeNull();
    });

    expect(toast.error).not.toHaveBeenCalled();
  });
});

describe('InlineEdit allowClear (#458 E-04)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  function enterEditAndClear(container: HTMLElement) {
    const displayEl = container.querySelector('[role="button"]') as HTMLElement;
    fireEvent.click(displayEl);
    const input = container.querySelector('input') as HTMLInputElement;
    fireEvent.change(input, { target: { value: '' } });
    fireEvent.keyDown(input, { key: 'Enter' });
  }

  it('emits an emptied value when allowClear is set', async () => {
    const onSave = vi.fn().mockResolvedValue(undefined);
    const { container } = render(
      <InlineEdit value="existing text" onSave={onSave} canEdit allowClear />,
    );

    enterEditAndClear(container);

    await waitFor(() => expect(onSave).toHaveBeenCalledWith(''));
  });

  it('drops an emptied value without allowClear (title-style fields)', async () => {
    const onSave = vi.fn().mockResolvedValue(undefined);
    const { container } = render(
      <InlineEdit value="existing text" onSave={onSave} canEdit />,
    );

    enterEditAndClear(container);

    await waitFor(() => {
      const input = container.querySelector('input');
      expect(input).toBeNull(); // editor closed
    });
    expect(onSave).not.toHaveBeenCalled();
  });

  it('does not emit a clear when the value was already empty', async () => {
    const onSave = vi.fn().mockResolvedValue(undefined);
    const { container } = render(
      <InlineEdit value="" onSave={onSave} canEdit allowClear placeholder="add" />,
    );

    enterEditAndClear(container);

    await waitFor(() => {
      const input = container.querySelector('input');
      expect(input).toBeNull();
    });
    expect(onSave).not.toHaveBeenCalled();
  });
});

/**
 * Multiline drafts had no working save affordance
 * (1) the unmount cleanup re-ran whenever the parent passed a new inline-arrow
 *     onDirtyChange, instantly self-reverting the dirty flag (so the
 *     pending-edits bar never appeared), and
 * (2) Ctrl+Enter was the only save path; blur cancelled. Visible Save/Cancel
 *     buttons now commit without being defeated by the textarea blur.
 */
describe('InlineEdit multiline (E-32)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  function renderMultiline(onDirtyChange: (d: boolean) => void, onSave = vi.fn()) {
    const view = render(
      <InlineEdit
        value="original"
        onSave={onSave}
        canEdit
        multiline
        onDirtyChange={onDirtyChange}
      />,
    );
    const displayEl = view.container.querySelector('[role="button"]') as HTMLElement;
    fireEvent.click(displayEl);
    return view;
  }

  it('keeps the dirty flag when the parent re-renders with a new onDirtyChange identity', () => {
    const dirtyCalls: boolean[] = [];
    const { container, rerender } = renderMultiline((d) => dirtyCalls.push(d));

    const textarea = container.querySelector('textarea') as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: 'edited value' } });
    expect(dirtyCalls).toEqual([true]);

    // Parent re-render with a NEW inline arrow — exactly what DetailPanel/
    // SourceQualityTab do. The old [emitDirtyChange]-dep cleanup fired
    // onDirtyChange(false) here, self-reverting the flag.
    rerender(
      <InlineEdit
        value="original"
        onSave={vi.fn()}
        canEdit
        multiline
        onDirtyChange={(d) => dirtyCalls.push(d)}
      />,
    );
    expect(dirtyCalls).toEqual([true]);
  });

  it('clears the dirty flag on true unmount', () => {
    const dirtyCalls: boolean[] = [];
    const { container, unmount } = renderMultiline((d) => dirtyCalls.push(d));
    const textarea = container.querySelector('textarea') as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: 'edited value' } });
    unmount();
    expect(dirtyCalls).toEqual([true, false]);
  });

  it('saves via the visible Save button despite the textarea blur-cancel', async () => {
    const onSave = vi.fn().mockResolvedValue(undefined);
    const { container, getByText } = renderMultiline(vi.fn(), onSave);

    const textarea = container.querySelector('textarea') as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: 'edited value' } });

    const saveBtn = getByText('common:save');
    // mousedown is prevented so blur→cancel can't fire first; click commits.
    fireEvent.mouseDown(saveBtn);
    fireEvent.click(saveBtn);

    await waitFor(() => {
      expect(onSave).toHaveBeenCalledWith('edited value');
    });
  });

  it('cancels via the visible Cancel button without saving', () => {
    const onSave = vi.fn();
    const { container, getByText } = renderMultiline(vi.fn(), onSave);

    const textarea = container.querySelector('textarea') as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: 'edited value' } });

    const cancelBtn = getByText('common:cancel');
    fireEvent.mouseDown(cancelBtn);
    fireEvent.click(cancelBtn);

    expect(onSave).not.toHaveBeenCalled();
    expect(container.querySelector('textarea')).toBeNull();
  });
});

/**
 * Tab from the textarea to the editor's own Save/Cancel
 * buttons must not blur-cancel — keyboard users need to reach the buttons.
 */
describe('InlineEdit multiline keyboard reachability (#528 review)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('keeps the editor open when focus moves to its own Save button, and Save commits', async () => {
    const onSave = vi.fn().mockResolvedValue(undefined);
    const { container, getByText } = render(
      <InlineEdit value="original" onSave={onSave} canEdit multiline />,
    );
    fireEvent.click(container.querySelector('[role="button"]') as HTMLElement);

    const textarea = container.querySelector('textarea') as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: 'edited value' } });

    const saveBtn = getByText('common:save');
    // Simulate Tab: blur with focus landing on the editor's own button.
    fireEvent.blur(textarea, { relatedTarget: saveBtn });
    expect(container.querySelector('textarea')).not.toBeNull();

    fireEvent.click(saveBtn);
    await waitFor(() => {
      expect(onSave).toHaveBeenCalledWith('edited value');
    });
  });

  it('still cancels when focus leaves the editor entirely', () => {
    const onSave = vi.fn();
    const { container } = render(
      <InlineEdit value="original" onSave={onSave} canEdit multiline />,
    );
    fireEvent.click(container.querySelector('[role="button"]') as HTMLElement);

    const textarea = container.querySelector('textarea') as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: 'edited value' } });
    fireEvent.blur(textarea, { relatedTarget: document.body });

    expect(container.querySelector('textarea')).toBeNull();
    expect(onSave).not.toHaveBeenCalled();
  });

  // The single-line editor's <input> needs an accessible name -- unlike
  // multiline mode, which carries a `title` hint. It only renders after a
  // click into edit mode, so the gating axe suite structurally cannot reach it.
  it('#1778 — the single-line input falls back to the caller-supplied placeholder as its accessible name', () => {
    const { container } = render(
      <InlineEdit value="" onSave={vi.fn()} canEdit placeholder="Dataset title" />,
    );

    fireEvent.click(container.querySelector('[role="button"]') as HTMLElement);

    const input = container.querySelector('input') as HTMLInputElement;
    expect(input).toHaveAccessibleName('Dataset title');
  });
});

describe('InlineEdit without edit rights', () => {
  it('shows a read-only viewer a neutral empty state instead of the edit prompt', () => {
    const { container } = render(
      <InlineEdit value="" onSave={vi.fn()} canEdit={false} placeholder="Add a description..." as="p" />,
    );

    expect(container).toHaveTextContent('common:notSet');
    expect(container).not.toHaveTextContent('Add a description...');
    expect(container.querySelector('[role="button"]')).toBeNull();
  });
});

describe('InlineEdit focus on activation', () => {
  // A frame callback that never runs: only focus taken synchronously on mount passes.
  beforeEach(() => {
    vi.stubGlobal('requestAnimationFrame', () => 0);
  });
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it.each([
    ['Enter', false, '{Enter}'],
    ['Space', false, ' '],
    ['Enter', true, '{Enter}'],
  ])('keeps every keystroke typed right after %s opens the editor (multiline: %s)', async (_name, multiline, key) => {
    const user = userEvent.setup();
    const { container } = render(
      <InlineEdit value="old" onSave={vi.fn()} canEdit multiline={multiline} saveOnBlur />,
    );

    const trigger = container.querySelector('[role="button"]') as HTMLElement;
    trigger.focus();
    await user.keyboard(key);
    await user.keyboard('Up');

    const field = container.querySelector(multiline ? 'textarea' : 'input') as HTMLInputElement;
    expect(field).toHaveFocus();
    expect(field.value).toBe('Up');
  });

  it('selects the existing text when a pointer opens the editor and stays open', async () => {
    const user = userEvent.setup();
    const { container } = render(<InlineEdit value="old text" onSave={vi.fn()} canEdit />);

    await user.click(container.querySelector('[role="button"]') as HTMLElement);

    const input = container.querySelector('input') as HTMLInputElement;
    expect(input).toHaveFocus();
    expect(input.selectionStart).toBe(0);
    expect(input.selectionEnd).toBe('old text'.length);
  });
});

describe('InlineEdit long unbroken values', () => {
  const url = 'https://example.test/' + 'a'.repeat(200);

  it('lets a read-only value break anywhere', () => {
    const { getByText } = render(<InlineEdit value={url} onSave={vi.fn()} canEdit={false} />);
    expect(getByText(url)).toHaveClass('[overflow-wrap:anywhere]');
  });

  it('lets an editable value break anywhere', () => {
    const { getByText } = render(<InlineEdit value={url} onSave={vi.fn()} />);
    expect(getByText(url)).toHaveClass('[overflow-wrap:anywhere]');
  });
});
