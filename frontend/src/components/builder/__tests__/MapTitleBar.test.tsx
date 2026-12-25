import { fireEvent, render, screen, within } from '@/test/test-utils';
import userEvent from '@testing-library/user-event';
import { MapTitleBar, type OverflowActions } from '../MapTitleBar';

// i18n mock — same defaultValue-passthrough pattern used in
// MapToolbar.test.tsx and LayerPanel.test.tsx in this dir, extended to
// interpolate {{var}} placeholders (matching real i18next) since
// saveButtonAriaLabel composes translated fragments via {{action}}/{{status}}.
vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, options?: { defaultValue?: string } & Record<string, unknown>) => {
      const template = options?.defaultValue ?? key;
      return template.replace(/\{\{(\w+)\}\}/g, (_match, name: string) =>
        options?.[name] != null ? String(options[name]) : '',
      );
    },
  }),
}));

function makeOverflow(overrides: Partial<OverflowActions> = {}): OverflowActions {
  return {
    onExportPNG: vi.fn(),
    onShowInfo: vi.fn(),
    onFork: vi.fn(),
    isForkPending: false,
    ...overrides,
  };
}

function defaultProps(
  overrides: Partial<React.ComponentProps<typeof MapTitleBar>> = {},
): React.ComponentProps<typeof MapTitleBar> {
  return {
    name: 'My Map',
    onNameChange: vi.fn(),
    onMarkDirty: vi.fn(),
    hasUnsavedChanges: false,
    isSaving: false,
    onSave: vi.fn(),
    overflow: makeOverflow(),
    ...overrides,
  };
}

describe('MapTitleBar', () => {
  it('lets the map name grow and truncate instead of capping its width', () => {
    render(<MapTitleBar {...defaultProps()} />);

    const input = screen.getByRole('textbox', { name: 'Map name' });
    expect(input.parentElement).not.toHaveClass('max-w-xs', 'shrink-0');
    expect(input.parentElement).toHaveClass('min-w-0');
    expect(input).toHaveClass('truncate');
    // A negative margin on the input would make the wrapper narrower than the text and clip it.
    expect(input).not.toHaveClass('-ms-1.5');
    expect(input.parentElement).toHaveClass('-ms-1.5');
  });

  it('keeps a minimum width for the description beside a long map name', () => {
    render(<MapTitleBar {...defaultProps({ onDescriptionChange: vi.fn() })} />);

    expect(screen.getByRole('textbox', { name: 'Description' })).toHaveClass('grow', 'shrink-0', 'basis-0', 'min-w-12', 'focus:min-w-32', 'sm:min-w-32');
  });

  it('typing into the name input fires onNameChange and onMarkDirty', () => {
    const onNameChange = vi.fn();
    const onMarkDirty = vi.fn();

    render(
      <MapTitleBar
        {...defaultProps({ name: 'My Map', onNameChange, onMarkDirty })}
      />,
    );

    // The map-name input has aria-label "Map name" (from t('mapNameLabel', { defaultValue: 'Map name' }))
    const input = screen.getByRole('textbox', { name: 'Map name' });
    fireEvent.change(input, { target: { value: 'New Name' } });

    expect(onNameChange).toHaveBeenCalledWith('New Name');
    expect(onMarkDirty).toHaveBeenCalledTimes(1);
  });

  it('description input renders only when onDescriptionChange is provided', () => {
    const { rerender } = render(
      <MapTitleBar {...defaultProps({ description: 'ignored without callback' })} />,
    );
    // Without the callback the description input is not rendered
    expect(screen.queryByRole('textbox', { name: 'Description' })).not.toBeInTheDocument();

    rerender(
      <MapTitleBar
        {...defaultProps({
          description: 'A nice map',
          onDescriptionChange: vi.fn(),
        })}
      />,
    );
    const desc = screen.getByRole('textbox', { name: 'Description' }) as HTMLInputElement;
    expect(desc).toBeInTheDocument();
    expect(desc.value).toBe('A nice map');
  });

  it('shows the unsaved-changes orange dot and "Save" label when hasUnsavedChanges=true', () => {
    render(
      <MapTitleBar
        {...defaultProps({ hasUnsavedChanges: true, isSaving: false })}
      />,
    );

    // The orange dot is identifiable by its aria-label
    expect(screen.getByLabelText('Unsaved changes')).toBeInTheDocument();
    // Save button shows the "Save" label (from t('actions.save', { defaultValue: 'Save' }))
    // The button itself uses the longer aria-label "Save (Cmd/Ctrl+S)" so query by text.
    expect(screen.getByText('Save')).toBeInTheDocument();
  });

  it('shows the all-saved indicator and "Saved" label when hasUnsavedChanges=false', () => {
    render(
      <MapTitleBar
        {...defaultProps({ hasUnsavedChanges: false, isSaving: false })}
      />,
    );

    // No "Unsaved changes" indicator
    expect(screen.queryByLabelText('Unsaved changes')).not.toBeInTheDocument();
    // Builder-save-status testid moved to the Save button itself; the
    // separate "[OK Saved]" badge was removed because it duplicated the button.
    const saveBtn = screen.getByTestId('builder-save-status');
    expect(saveBtn).toHaveTextContent('Saved');
    expect(saveBtn).toHaveAttribute('data-save-status', 'saved');
    // Only one element renders the "Saved" text now (visible label inside the
    // button); the sr-only span renders the same status label so AT users hear
    // it too — that's the same single element from a "save state element"
    // standpoint, not a duplicate badge.
  });

  it('disables the save button and shows a spinner when isSaving=true', () => {
    const { container } = render(
      <MapTitleBar
        {...defaultProps({ hasUnsavedChanges: true, isSaving: true })}
      />,
    );

    // Save button is disabled while saving (query by aria-label so we don't
    // accidentally match the Share/More-actions buttons).
    const saveBtn = screen.getByRole('button', { name: /^Save \(/ });
    expect(saveBtn).toBeDisabled();
    // Loader2 from lucide-react renders an SVG with class "animate-spin"
    const spinner = container.querySelector('.animate-spin');
    expect(spinner).not.toBeNull();
  });

  it('shows failed save state with a retry action', () => {
    render(
      <MapTitleBar
        {...defaultProps({
          hasUnsavedChanges: true,
          isSaving: false,
          saveStatus: 'failed',
          isSaveRetryable: true,
        })}
      />,
    );

    // Testid now lives on the Save button itself
    const saveBtn = screen.getByTestId('builder-save-status');
    expect(saveBtn).toHaveAttribute('data-save-status', 'failed');
    // The status text moved OUT of the button (its aria-label
    // overrode the old inner sr-only span) into the adjacent status region;
    // the aria-label folds the status in ("Retry save, Save failed").
    expect(screen.getByRole('status')).toHaveTextContent('Save failed');
    expect(screen.getByRole('button', { name: /^Retry save/ })).toHaveTextContent('Retry');
  });

  it('offers a reload, not a retry, when another session changed the map', () => {
    const reload = vi.fn();
    vi.stubGlobal('location', { ...window.location, reload });
    const onSave = vi.fn();
    render(
      <MapTitleBar
        {...defaultProps({ hasUnsavedChanges: true, saveStatus: 'failed', isSaveRetryable: false, onSave })}
      />,
    );

    const button = screen.getByRole('button', { name: /reload, Save failed$/ });
    expect(screen.queryByText('Retry')).not.toBeInTheDocument();
    fireEvent.click(button);

    expect(reload).toHaveBeenCalledOnce();
    expect(onSave).not.toHaveBeenCalled();
    vi.unstubAllGlobals();
  });

  // The button's aria-label used to override the sr-only status
  // span inside it (aria-label wins over element contents in the
  // accessible-name computation), so the save state never reached AT.
  it('folds the save status into the Save button name and mirrors it in a role="status" region', () => {
    const { rerender } = render(
      <MapTitleBar {...defaultProps({ hasUnsavedChanges: true })} />,
    );

    // Accessible name carries both the action and the status.
    expect(
      screen.getByRole('button', { name: /^Save \(.*\), Unsaved changes$/ }),
    ).toBeInTheDocument();

    // Persistent live region announces status CHANGES without focus.
    const region = screen.getByRole('status');
    expect(region).toHaveTextContent('Unsaved changes');

    rerender(
      <MapTitleBar {...defaultProps({ hasUnsavedChanges: true, isSaving: true })} />,
    );
    expect(screen.getByRole('status')).toHaveTextContent('Saving...');

    rerender(<MapTitleBar {...defaultProps({ hasUnsavedChanges: false })} />);
    expect(screen.getByRole('status')).toHaveTextContent('Saved');
  });

  it('clicking the save button fires onSave', () => {
    const onSave = vi.fn();
    render(
      <MapTitleBar
        {...defaultProps({ hasUnsavedChanges: true, isSaving: false, onSave })}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /^Save \(/ }));
    expect(onSave).toHaveBeenCalledTimes(1);
  });

  it('renders the Share button only when onShare is provided and forwards clicks', () => {
    const { rerender } = render(<MapTitleBar {...defaultProps()} />);
    // Without onShare → no Share button
    expect(screen.queryByRole('button', { name: 'Share' })).not.toBeInTheDocument();

    const onShare = vi.fn();
    rerender(<MapTitleBar {...defaultProps({ onShare })} />);

    const shareBtn = screen.getByRole('button', { name: 'Share' });
    expect(shareBtn).toBeInTheDocument();
    fireEvent.click(shareBtn);
    expect(onShare).toHaveBeenCalledTimes(1);
  });

  it('overflow dropdown exposes Download PNG / Map info / Duplicate map and disables Duplicate when isForkPending', async () => {
    // Radix DropdownMenu requires userEvent (full pointer-event simulation)
    // — fireEvent.click on the trigger leaves data-state="closed" and the
    // portal never renders. Match the DatasetDetailHeader.test.tsx pattern.
    const user = userEvent.setup();
    const onExportPNG = vi.fn();
    const onShowInfo = vi.fn();
    const onFork = vi.fn();
    const overflow = makeOverflow({
      onExportPNG,
      onShowInfo,
      onFork,
      isForkPending: true,
    });

    render(<MapTitleBar {...defaultProps({ overflow })} />);

    // Open the dropdown
    await user.click(screen.getByRole('button', { name: 'More actions' }));

    const downloadItem = await screen.findByRole('menuitem', { name: /Download PNG/i });
    const infoItem = screen.getByRole('menuitem', { name: /Map info/i });
    // While the fork is pending the item shows in-flight feedback —
    // "Duplicating…" + spinner — instead of the idle "Duplicate map" label.
    const forkItem = screen.getByRole('menuitem', { name: /Duplicating/i });
    expect(forkItem.querySelector('.animate-spin')).not.toBeNull();

    expect(downloadItem).toBeInTheDocument();
    expect(infoItem).toBeInTheDocument();
    // Duplicate map is marked disabled when isForkPending=true (Radix sets
    // data-disabled="" + aria-disabled="true"). This is the contract — the
    // visible/programmatic disabled state. (Radix DropdownMenuItem does
    // forward onClick on mouse-clicks even when data-disabled is set, so the
    // disabled gate is enforced via the data-/aria- attributes that drive
    // styling and assistive-tech announcements, not by suppressing onClick.)
    expect(forkItem).toHaveAttribute('data-disabled');
    expect(forkItem).toHaveAttribute('aria-disabled', 'true');

    // Click an active item — Radix closes the menu afterwards.
    await user.click(downloadItem);
    expect(onExportPNG).toHaveBeenCalledTimes(1);

    // Reopen the menu and click Map info
    await user.click(screen.getByRole('button', { name: 'More actions' }));
    const infoAgain = await screen.findByRole('menuitem', { name: /Map info/i });
    await user.click(infoAgain);
    expect(onShowInfo).toHaveBeenCalledTimes(1);
  });

  it('Duplicate map menuitem is enabled and clickable when isForkPending=false', async () => {
    const user = userEvent.setup();
    const onFork = vi.fn();
    const overflow = makeOverflow({ onFork, isForkPending: false });

    render(<MapTitleBar {...defaultProps({ overflow })} />);

    await user.click(screen.getByRole('button', { name: 'More actions' }));
    const forkItem = await screen.findByRole('menuitem', { name: /Duplicate map/i });
    // Sanity: not disabled when isForkPending=false
    expect(forkItem).not.toHaveAttribute('data-disabled');

    // within() narrows queries to the menuitem subtree (defensive against
    // portal-rendering quirks in different Radix versions).
    within(forkItem).getByText(/Duplicate map/i);

    await user.click(forkItem);
    expect(onFork).toHaveBeenCalledTimes(1);
  });

  // "View as viewer" overflow item.
  it('overflow dropdown omits "View as viewer" when onViewAsViewer is not provided', async () => {
    const user = userEvent.setup();
    render(<MapTitleBar {...defaultProps({ overflow: makeOverflow() })} />);

    await user.click(screen.getByRole('button', { name: 'More actions' }));
    await screen.findByRole('menuitem', { name: /Download PNG/i });
    expect(screen.queryByRole('menuitem', { name: /View as viewer/i })).not.toBeInTheDocument();
  });

  it('overflow dropdown exposes "View as viewer" and invokes onViewAsViewer when clicked', async () => {
    const user = userEvent.setup();
    const onViewAsViewer = vi.fn();
    const overflow = makeOverflow({ onViewAsViewer });

    render(<MapTitleBar {...defaultProps({ overflow })} />);

    await user.click(screen.getByRole('button', { name: 'More actions' }));
    const viewAsViewerItem = await screen.findByRole('menuitem', { name: /View as viewer/i });
    await user.click(viewAsViewerItem);
    expect(onViewAsViewer).toHaveBeenCalledTimes(1);
  });
});
