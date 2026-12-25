import { fireEvent, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { PendingEditsBar } from '@/components/dataset/PendingEditsBar';
import { InlineEdit } from '@/components/dataset/InlineEdit';

describe('PendingEditsBar', () => {
  it('does not render when there are no pending edits', () => {
    render(
      <PendingEditsBar
        pendingCount={0}
        onSaveAll={vi.fn()}
        onCancelAll={vi.fn()}
      />,
    );

    expect(screen.queryByTestId('pending-edits-bar')).not.toBeInTheDocument();
  });

  it('tells the toast region how high it reaches, only while it is shown', () => {
    const rect = vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect')
      .mockReturnValue({ top: window.innerHeight - 75 } as DOMRect);
    const clearance = () => document.documentElement.style.getPropertyValue('--pending-edits-clearance');
    const bar = (pendingCount: number) => (
      <PendingEditsBar pendingCount={pendingCount} onSaveAll={vi.fn()} onCancelAll={vi.fn()} />
    );

    const { rerender } = render(bar(1));
    expect(clearance()).toBe('75px');

    rect.mockReturnValue({ top: window.innerHeight - 180 } as DOMRect);
    fireEvent.scroll(window);
    expect(clearance()).toBe('180px');

    rerender(bar(0));
    expect(clearance()).toBe('');
    rect.mockRestore();
  });

  it('brings the editor being typed in into view when it appears', async () => {
    const scrollIntoView = vi.fn();
    Element.prototype.scrollIntoView = scrollIntoView;
    const editor = <InlineEdit value="" onSave={vi.fn()} multiline initialEditing />;
    const bar = (pendingCount: number) => (
      <>{editor}<PendingEditsBar pendingCount={pendingCount} onSaveAll={vi.fn()} onCancelAll={vi.fn()} /></>
    );
    const { rerender } = render(bar(0));
    expect(scrollIntoView).not.toHaveBeenCalled();
    rerender(bar(1));
    expect(scrollIntoView).toHaveBeenCalledTimes(1);
    expect(scrollIntoView.mock.contexts[0]).toHaveAttribute('data-inline-editor');
  });

  it('renders pending count and action buttons when drafts are dirty', () => {
    render(
      <PendingEditsBar
        pendingCount={2}
        onSaveAll={vi.fn()}
        onCancelAll={vi.fn()}
      />,
    );

    expect(screen.getByTestId('pending-edits-bar')).toBeInTheDocument();
    expect(screen.getByTestId('pending-edits-count')).toHaveTextContent('2 unsaved changes');
    expect(screen.getByTestId('pending-edits-save')).toHaveTextContent('Save');
    expect(screen.getByTestId('pending-edits-cancel')).toHaveTextContent('Discard');
  });

  it('wires save and cancel actions to callbacks', async () => {
    const user = userEvent.setup();
    const onSaveAll = vi.fn();
    const onCancelAll = vi.fn();

    render(
      <PendingEditsBar
        pendingCount={1}
        onSaveAll={onSaveAll}
        onCancelAll={onCancelAll}
      />,
    );

    await user.click(screen.getByTestId('pending-edits-cancel'));
    await user.click(screen.getByTestId('pending-edits-save'));

    expect(onCancelAll).toHaveBeenCalledTimes(1);
    expect(onSaveAll).toHaveBeenCalledTimes(1);
  });

  it('shows saving state and disables both buttons while submitting', () => {
    render(
      <PendingEditsBar
        pendingCount={1}
        onSaveAll={vi.fn()}
        onCancelAll={vi.fn()}
        isSaving
      />,
    );

    expect(screen.getByTestId('pending-edits-save')).toBeDisabled();
    expect(screen.getByTestId('pending-edits-save')).toHaveTextContent('Saving...');
    // Discard must be disabled mid-save so it can't fire a
    // misleading "discarded" toast after the PATCH has already committed.
    expect(screen.getByTestId('pending-edits-cancel')).toBeDisabled();
  });
});

describe('InlineEdit dirty lifecycle', () => {
  it('emits dirty state changes while editing and canceling', async () => {
    const user = userEvent.setup();
    const onDirtyChange = vi.fn();

    render(
      <InlineEdit
        value="Original summary"
        onSave={vi.fn().mockResolvedValue(undefined)}
        onDirtyChange={onDirtyChange}
      />,
    );

    await user.click(screen.getByRole('button', { name: 'Original summary' }));

    const input = screen.getByDisplayValue('Original summary');
    await user.clear(input);
    await user.type(input, 'Updated summary');

    expect(onDirtyChange).toHaveBeenCalledWith(true);

    await user.keyboard('{Escape}');

    expect(onDirtyChange).toHaveBeenCalledWith(false);
  });
});
