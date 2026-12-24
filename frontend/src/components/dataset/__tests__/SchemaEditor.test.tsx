import { render, screen, fireEvent, act, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { ApiError } from '@/api/client';
import { onTestFinished, vi } from 'vitest';
import { toast } from 'sonner';
import userEvent from '@testing-library/user-event';
import { SchemaEditor } from '@/components/dataset/SchemaEditor';
import { useAddColumn, useDropColumn } from '@/hooks/use-features';
import { queryKeys } from '@/lib/query-keys';
import { useAuthStore } from '@/stores/auth-store';

vi.mock('react-i18next', async (importOriginal) => ({
  ...(await importOriginal<typeof import('react-i18next')>()),
  useTranslation: () => ({
    t: (key: string, opts?: { defaultValue?: string }) => opts?.defaultValue ?? key,
  }),
}));

vi.mock('sonner', () => ({
  toast: { error: vi.fn(), success: vi.fn() },
}));

vi.mock('@/hooks/use-features', async (importOriginal) => {
  const hooks = await importOriginal<typeof import('@/hooks/use-features')>();
  return { ...hooks, useAddColumn: vi.fn(), useDropColumn: vi.fn(hooks.useDropColumn) };
});

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock('@/api/client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/client')>()),
  apiFetch,
}));

Object.defineProperty(Element.prototype, 'scrollIntoView', {
  configurable: true,
  value: vi.fn(),
});

const COLUMNS = [
  { name: 'name', type: 'character varying' },
  { name: 'value', type: 'integer' },
];

function renderEditor(datasetId = 'test-ds') {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const result = render(
    <SchemaEditor
      datasetId={datasetId}
      columns={COLUMNS}
      open
      onOpenChange={vi.fn()}
    />,
    { wrapper: ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider> },
  );
  return { ...result, client };
}

// Radix keeps a closing dialog mounted while its CSS animation runs.
function holdClosingDialogs() {
  const computedStyle = window.getComputedStyle;
  const styles = vi.spyOn(window, 'getComputedStyle').mockImplementation((element, pseudo) =>
    Object.defineProperty(computedStyle(element, pseudo), 'animationName', {
      configurable: true,
      get: () => element.getAttribute('data-state') ?? 'none',
    }));
  onTestFinished(() => styles.mockRestore());
}

async function openPreview() {
  fireEvent.click(screen.getAllByTitle('schema.removeColumn')[0]);
  const confirm = await screen.findByRole('button', { name: 'common:confirm' });
  await waitFor(() => expect(confirm).toBeEnabled());
  return confirm;
}

describe('SchemaEditor (E-38/E-49/E-50)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(useDropColumn).mockReset();
    useAuthStore.setState({ sessionEpoch: 0, user: null });
    vi.mocked(useAddColumn).mockReturnValue({
      mutate: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof useAddColumn>);
    apiFetch.mockReset().mockResolvedValue({ map_count: 0, column_version: 'initial' });
  });

  it('E-49: name input and type select carry accessible names', () => {
    renderEditor();
    expect(
      screen.getByRole('textbox', { name: 'schema.addColumn' }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole('combobox', { name: 'schema.columnType' }),
    ).toBeInTheDocument();
  });

  it('E-38: a reserved name announces an associated validation error', () => {
    renderEditor();
    const input = screen.getByRole('textbox', { name: 'schema.addColumn' });
    fireEvent.change(input, { target: { value: 'gid' } });
    fireEvent.click(screen.getByRole('button', { name: /schema\.add$/ }));

    const alert = screen.getByRole('alert');
    expect(alert).toHaveTextContent('schema.validation.reserved');
    expect(input).toHaveAttribute('aria-invalid', 'true');
    expect(input.getAttribute('aria-describedby')).toBe(alert.id);
    // ...and typing clears it
    fireEvent.change(input, { target: { value: 'gid2' } });
    expect(screen.queryByRole('alert')).toBeNull();
    expect(input).not.toHaveAttribute('aria-invalid');
  });

  it.each([
    'gid', 'geom', 'geom_4326', 'id', 'fid', 'ogc_fid',
    'tableoid', 'xmin', 'cmin', 'xmax', 'cmax', 'ctid',
  ])('refuses the reserved name %s without asking the server', (name) => {
    const mutate = vi.fn();
    vi.mocked(useAddColumn).mockReturnValue({ mutate, isPending: false } as unknown as ReturnType<typeof useAddColumn>);
    renderEditor();
    fireEvent.change(screen.getByRole('textbox', { name: 'schema.addColumn' }), { target: { value: name } });
    fireEvent.click(screen.getByRole('button', { name: /schema\.add$/ }));

    expect(screen.getByRole('alert')).toHaveTextContent('schema.validation.reserved');
    expect(mutate).not.toHaveBeenCalled();
  });

  it('disables confirmation while loading and ignores a cancelled preview that arrives late', async () => {
    let finish!: () => void;
    const pending = new Promise((resolve) => {
      finish = () => resolve({ map_count: 5, column_version: 'cancelled' });
    });
    apiFetch.mockReturnValueOnce(pending);
    renderEditor();
    fireEvent.click(screen.getAllByTitle('schema.removeColumn')[0]);
    expect(await screen.findByRole('button', { name: 'common:confirm' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: 'common:cancel' }));
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
    const confirm = await openPreview();
    await act(async () => {
      finish();
      await pending;
    });
    expect(screen.queryByText('schema.usedByMaps')).toBeNull();
    fireEvent.click(confirm);
    await waitFor(() => expect(apiFetch).toHaveBeenCalledWith(
      '/layers/test-ds/columns/name?expected_column_version=initial', { method: 'DELETE' },
    ));
  });

  it('keeps the reviewed warning and version across a background refresh', async () => {
    apiFetch.mockResolvedValueOnce({ map_count: 2, column_version: 'reviewed' });
    const { client, rerender } = renderEditor();
    const confirm = await openPreview();
    expect(screen.getByText('schema.usedByMaps')).toBeInTheDocument();
    await act(() => client.invalidateQueries());
    rerender(<SchemaEditor datasetId="test-ds" columns={[...COLUMNS]} open onOpenChange={vi.fn()} />);
    expect(screen.getByText('schema.usedByMaps')).toBeInTheDocument();
    fireEvent.click(confirm);
    await waitFor(() => expect(apiFetch).toHaveBeenCalledWith(
      '/layers/test-ds/columns/name?expected_column_version=reviewed', { method: 'DELETE' },
    ));
  });

  it.each(['failure', 'missing version'])('blocks a preview with %s until retry', async (outcome) => {
    if (outcome === 'failure') apiFetch.mockRejectedValueOnce(new Error('offline'));
    else apiFetch.mockResolvedValueOnce({ map_count: 0 });
    renderEditor();
    fireEvent.click(screen.getAllByTitle('schema.removeColumn')[0]);
    expect(await screen.findByRole('alert')).toHaveTextContent('schema.previewFailed');
    const confirm = screen.getByRole('button', { name: 'common:confirm' });
    expect(confirm).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: 'common:actions.retry' }));
    await waitFor(() => expect(confirm).toBeEnabled());
    expect(apiFetch).toHaveBeenCalledTimes(2);
  });

  it('fetches a new preview after cancellation and requires review after a conflict', async () => {
    apiFetch.mockResolvedValueOnce({ map_count: 0, column_version: 'cancelled' })
      .mockResolvedValueOnce({ map_count: 1, column_version: 'reviewed' })
      .mockRejectedValueOnce(new ApiError('Changed', 409, { code: 'column_changed' }));
    const { client } = renderEditor();
    const invalidate = vi.spyOn(client, 'invalidateQueries');
    await openPreview();
    expect(screen.queryByText('schema.usedByMaps')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'common:cancel' }));
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
    const confirm = await openPreview();
    expect(screen.getByRole('status')).toHaveTextContent('schema.usedByMaps');
    fireEvent.click(confirm);
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith('schema.columnChanged'));
    expect(apiFetch).toHaveBeenLastCalledWith(
      '/layers/test-ds/columns/name?expected_column_version=reviewed', { method: 'DELETE' },
    );
    expect(invalidate).toHaveBeenCalledWith({ queryKey: queryKeys.datasets.detail('test-ds') });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: queryKeys.datasets.rowsPrefix('test-ds') });
    expect(screen.queryByRole('alertdialog')).toBeNull();
  });

  it.each(['dataset', 'session'])('clears confirmation on a %s change', async (change) => {
    const { rerender } = renderEditor();
    await openPreview();
    if (change === 'session') act(() => useAuthStore.setState({ sessionEpoch: 1 }));
    else rerender(<SchemaEditor datasetId="other" columns={COLUMNS} open onOpenChange={vi.fn()} />);
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
    await openPreview();
    expect(apiFetch).toHaveBeenCalledTimes(2);
  });

  it('returns keyboard focus to the remove button while a removal runs and after it is refused', async () => {
    let refuse!: (error: Error) => void;
    apiFetch
      .mockResolvedValueOnce({ map_count: 0, column_version: 'reviewed' })
      .mockImplementationOnce(() => new Promise((_resolve, reject) => { refuse = reject; }));
    const user = userEvent.setup();
    renderEditor();
    const remove = screen.getAllByTitle('schema.removeColumn')[0];
    await user.click(remove);
    const confirm = await screen.findByRole('button', { name: 'common:confirm' });
    await waitFor(() => expect(confirm).toBeEnabled());
    confirm.focus();
    await user.keyboard('{Enter}');

    await waitFor(() => expect(remove).toHaveFocus());
    expect(remove).toHaveAttribute('aria-disabled', 'true');
    await user.keyboard('{Enter}');
    expect(apiFetch).toHaveBeenCalledTimes(2);
    await act(async () => refuse(new ApiError('conflict', 409, { code: 'column_changed' })));
    expect(remove).toHaveFocus();
  });

  it('preserves a new column name typed while the previous add is pending', () => {
    let onSuccess: (() => void) | undefined;
    const mutate = vi.fn((_variables, options) => {
      onSuccess = options?.onSuccess;
    });
    vi.mocked(useAddColumn).mockReturnValue({
      mutate,
      isPending: false,
    } as unknown as ReturnType<typeof useAddColumn>);
    renderEditor();

    const input = screen.getByRole('textbox', { name: 'schema.addColumn' });
    fireEvent.change(input, { target: { value: 'first_column' } });
    fireEvent.click(screen.getByRole('button', { name: /schema\.add$/ }));
    fireEvent.change(input, { target: { value: 'next_column' } });
    onSuccess?.();

    expect(input).toHaveValue('next_column');
  });

  it('preserves a changed type while the previous add is pending', async () => {
    let onSuccess: (() => void) | undefined;
    vi.mocked(useAddColumn).mockReturnValue({
      mutate: vi.fn((_variables, options) => {
        onSuccess = options?.onSuccess;
      }),
      isPending: false,
    } as unknown as ReturnType<typeof useAddColumn>);
    renderEditor();

    fireEvent.change(screen.getByRole('textbox', { name: 'schema.addColumn' }), {
      target: { value: 'new_column' },
    });
    fireEvent.click(screen.getByRole('button', { name: /schema\.add$/ }));
    const typeSelect = screen.getByRole('combobox', { name: 'schema.columnType' });
    fireEvent.keyDown(typeSelect, { key: 'ArrowDown' });
    fireEvent.click(await screen.findByRole('option', { name: 'integer' }));
    onSuccess?.();

    expect(screen.getByRole('combobox', { name: 'schema.columnType' }))
      .toHaveTextContent('integer');
  });

  it('ignores an add completion after dataset A is left and reopened', () => {
    let onSuccess: (() => void) | undefined;
    vi.mocked(useAddColumn).mockReturnValue({
      mutate: vi.fn((_variables, options) => {
        onSuccess = options?.onSuccess;
      }),
      isPending: false,
    } as unknown as ReturnType<typeof useAddColumn>);
    const { rerender } = renderEditor('dataset-a');
    const input = screen.getByRole('textbox', { name: 'schema.addColumn' });
    fireEvent.change(input, { target: { value: 'first_column' } });
    fireEvent.click(screen.getByRole('button', { name: /schema\.add$/ }));

    rerender(<SchemaEditor datasetId="dataset-b" columns={COLUMNS} open onOpenChange={vi.fn()} />);
    rerender(<SchemaEditor datasetId="dataset-a" columns={COLUMNS} open onOpenChange={vi.fn()} />);
    fireEvent.change(screen.getByRole('textbox', { name: 'schema.addColumn' }), {
      target: { value: 'current_column' },
    });
    onSuccess?.();

    expect(screen.getByRole('textbox', { name: 'schema.addColumn' }))
      .toHaveValue('current_column');
  });

  it('ignores an add completion after the auth session changes', () => {
    let onSuccess: (() => void) | undefined;
    vi.mocked(useAddColumn).mockReturnValue({
      mutate: vi.fn((_variables, options) => {
        onSuccess = options?.onSuccess;
      }),
      isPending: false,
    } as unknown as ReturnType<typeof useAddColumn>);
    renderEditor();
    const input = screen.getByRole('textbox', { name: 'schema.addColumn' });
    fireEvent.change(input, { target: { value: 'new_column' } });
    fireEvent.click(screen.getByRole('button', { name: /schema\.add$/ }));

    useAuthStore.setState({ sessionEpoch: 1 });
    onSuccess?.();

    expect(input).toHaveValue('new_column');
  });

  it.each(['click', 'Enter'])('cannot add a column by %s while the dialog is closing', (action) => {
    holdClosingDialogs();
    const addColumn = vi.fn();
    vi.mocked(useAddColumn).mockReturnValue({
      mutate: addColumn,
      isPending: false,
    } as unknown as ReturnType<typeof useAddColumn>);
    const { rerender } = renderEditor();
    const input = screen.getByRole('textbox', { name: 'schema.addColumn' });
    const add = screen.getByRole('button', { name: /schema\.add$/ });
    fireEvent.change(input, { target: { value: 'status' } });
    expect(add).toBeEnabled();

    rerender(<SchemaEditor datasetId="test-ds" columns={COLUMNS} open={false} onOpenChange={vi.fn()} />);
    expect(input).toBeInTheDocument();
    expect(input).toHaveValue('status');
    expect(add).toBeDisabled();
    if (action === 'click') fireEvent.click(add);
    else fireEvent.keyDown(input, { key: 'Enter' });
    expect(addColumn).not.toHaveBeenCalled();

    rerender(<SchemaEditor datasetId="test-ds" columns={COLUMNS} open onOpenChange={vi.fn()} />);
    fireEvent.click(add);
    expect(addColumn).toHaveBeenCalledOnce();
  });

  it('cannot open a removal while the dialog is closing', async () => {
    holdClosingDialogs();
    const { rerender } = renderEditor();
    const remove = screen.getAllByTitle('schema.removeColumn')[0];
    rerender(<SchemaEditor datasetId="test-ds" columns={COLUMNS} open={false} onOpenChange={vi.fn()} />);
    expect(remove).toBeInTheDocument();
    expect(remove).toBeDisabled();
    await act(async () => { fireEvent.click(remove); });
    expect(screen.queryByRole('alertdialog')).toBeNull();
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it.each(['reviewed', 'loading'])('cannot confirm a %s removal while the dialog is closing', async (state) => {
    holdClosingDialogs();
    let finishPreview!: (value: unknown) => void;
    if (state === 'loading') apiFetch.mockReturnValueOnce(new Promise((resolve) => { finishPreview = resolve; }));
    const { rerender } = renderEditor();
    fireEvent.click(screen.getAllByTitle('schema.removeColumn')[0]);
    const confirm = await screen.findByRole('button', { name: 'common:confirm' });
    if (state === 'reviewed') await waitFor(() => expect(confirm).toBeEnabled());

    rerender(<SchemaEditor datasetId="test-ds" columns={COLUMNS} open={false} onOpenChange={vi.fn()} />);
    if (state === 'loading') await act(async () => finishPreview({ map_count: 0, column_version: 'late' }));
    expect(confirm).toBeInTheDocument();
    expect(confirm).toBeDisabled();
    await act(async () => { fireEvent.click(confirm); });
    expect(apiFetch).toHaveBeenCalledOnce();
  });

  it('finishes a submitted removal after the dialog closes', async () => {
    const { rerender } = renderEditor();
    const confirm = await openPreview();
    let finishDrop!: () => void;
    apiFetch.mockReturnValueOnce(new Promise<void>((resolve) => { finishDrop = resolve; }));
    fireEvent.click(confirm);
    rerender(<SchemaEditor datasetId="test-ds" columns={COLUMNS} open={false} onOpenChange={vi.fn()} />);
    await act(async () => finishDrop());
    expect(apiFetch).toHaveBeenCalledTimes(2);
    expect(toast.success).toHaveBeenCalledWith('schema.columnRemoved');
  });

  it('finishes a submitted add after the dialog closes', () => {
    let callbacks!: { onSuccess: () => void };
    const addColumn = vi.fn((_variables, options) => { callbacks = options; });
    vi.mocked(useAddColumn).mockReturnValue({
      mutate: addColumn,
      isPending: false,
    } as unknown as ReturnType<typeof useAddColumn>);
    const { rerender } = renderEditor();
    fireEvent.change(screen.getByRole('textbox', { name: 'schema.addColumn' }), { target: { value: 'status' } });
    fireEvent.click(screen.getByRole('button', { name: /schema\.add$/ }));
    rerender(<SchemaEditor datasetId="test-ds" columns={COLUMNS} open={false} onOpenChange={vi.fn()} />);
    act(() => callbacks.onSuccess());
    expect(addColumn).toHaveBeenCalledOnce();
    expect(toast.success).toHaveBeenCalledWith('schema.columnAdded');
  });

  it('ignores repeated Enter submissions while an add is pending', () => {
    const mutate = vi.fn();
    vi.mocked(useAddColumn).mockReturnValue({
      mutate,
      isPending: false,
    } as unknown as ReturnType<typeof useAddColumn>);
    renderEditor();

    const input = screen.getByRole('textbox', { name: 'schema.addColumn' });
    fireEvent.change(input, { target: { value: 'new_column' } });
    fireEvent.keyDown(input, { key: 'Enter' });
    fireEvent.keyDown(input, { key: 'Enter' });

    expect(mutate).toHaveBeenCalledTimes(1);
  });
});


describe('schema response scope', () => {
  it.each(['success', 'failure'])('preserves a newer drop confirmation after old %s', async (outcome) => {
    vi.clearAllMocks();
    let callbacks: { onSuccess: () => void; onError: (error: Error) => void };
    vi.mocked(useAddColumn).mockReturnValue({ mutate: vi.fn(), isPending: false } as unknown as ReturnType<typeof useAddColumn>);
    vi.mocked(useDropColumn).mockReturnValue({
      mutate: vi.fn((_variables, options) => { callbacks = options; }),
      isPending: false,
    } as unknown as ReturnType<typeof useDropColumn>);
    apiFetch.mockReset().mockResolvedValue({ map_count: 0, column_version: 'first' });
    const { rerender } = renderEditor('dataset-a');
    fireEvent.click(await openPreview());
    rerender(<SchemaEditor datasetId="dataset-b" columns={COLUMNS} open onOpenChange={vi.fn()} />);
    fireEvent.click(screen.getAllByTitle('schema.removeColumn')[1]);
    await screen.findByRole('alertdialog');
    act(() => {
      if (outcome === 'success') callbacks.onSuccess();
      else callbacks.onError(new Error('Old failure'));
    });
    expect(screen.getByRole('button', { name: 'common:confirm' })).toBeInTheDocument();
    expect(toast.success).not.toHaveBeenCalled();
    expect(toast.error).not.toHaveBeenCalled();
  });
});
