import { beforeEach, describe, expect, it, vi } from 'vitest';
import userEvent from '@testing-library/user-event';
import { toast } from 'sonner';
import { act, render, screen, waitFor } from '@/test/test-utils';
import { listAttributes, updateAttribute } from '@/api/datasets';
import type { AttributeMetadataResponse } from '@/types/api';
import { AttributeMetadataTable } from '../AttributeMetadataTable';

const mutateAsync = vi.fn();
const guard = { active: expect.any(Function), version: undefined };
const { useAttributes, useUpdateAttribute } = vi.hoisted(() => ({
  useAttributes: vi.fn(),
  useUpdateAttribute: vi.fn(),
}));
let mockPending = false;
let timeUnits: string | null;
let depth: { units: string | null; semantic_role: string | null };
beforeEach(() => {
  vi.clearAllMocks();
  mutateAsync.mockReset().mockResolvedValue({});
  mockPending = false;
  timeUnits = null;
  depth = { units: 'metres', semantic_role: null };
  useAttributes.mockImplementation(attributes);
  useUpdateAttribute.mockImplementation(() => ({ mutateAsync, isPending: mockPending }));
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

const attribute = (field: string, data_type: string, units: string | null = null) => ({
  id: field,
  dataset_id: 'ds-1',
  field_name: field,
  data_type,
  units,
  title: null,
  description: null,
  semantic_role: null,
  is_current: true,
  ordinal_position: 1,
});

vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }));
vi.mock('@/api/datasets', () => ({ listAttributes: vi.fn(), updateAttribute: vi.fn() }));
vi.mock('@/components/dataset/hooks/use-dataset', () => ({ useAttributes, useUpdateAttribute }));

function attributes() {
  return {
    isLoading: false,
    data: {
      attributes: [
        { ...attribute('time', 'bigint', timeUnits), semantic_role: timeUnits ? 'temporal' : null },
        attribute('mag', 'double precision'),
        { ...attribute('stamp', 'bigint', 'epoch_seconds'), semantic_role: 'temporal' },
        { ...attribute('stale', 'bigint', 'epoch_seconds'), semantic_role: 'identifier' },
        { ...attribute('recoded', 'bigint', 'epoch_seconds'), semantic_role: 'measure' },
        { ...attribute('depth', 'integer'), ...depth },
      ],
      total: 6,
    },
  };
}

describe('AttributeMetadataTable timestamp picker', () => {
  it('offers the timestamp choice for an integer column only and saves unit and role', async () => {
    render(<AttributeMetadataTable datasetId="ds-1" canEdit />);

    expect(screen.queryByRole('combobox', { name: /mag/ })).not.toBeInTheDocument();
    await userEvent.selectOptions(
      screen.getByRole('combobox', { name: /time/ }),
      'Timestamp (milliseconds)',
    );

    expect(mutateAsync).toHaveBeenCalledWith({
      guard, attributeId: 'time',
      data: { units: 'epoch_milliseconds', semantic_role: 'temporal' },
    });
  });

  it('switching back to Number clears only the epoch unit, not the role', async () => {
    render(<AttributeMetadataTable datasetId="ds-1" canEdit />);

    await userEvent.selectOptions(screen.getByRole('combobox', { name: /stamp/ }), 'Number');

    expect(mutateAsync).toHaveBeenCalledWith({ guard, attributeId: 'stamp', data: { units: null } });
  });

  it('shows a free-text unit as Number and leaves it alone until a choice is made', async () => {
    render(<AttributeMetadataTable datasetId="ds-1" canEdit />);

    expect(screen.getByRole('combobox', { name: /depth/ })).toHaveValue('');
    expect(screen.getByText('metres')).toBeInTheDocument();
    expect(mutateAsync).not.toHaveBeenCalled();
  });

  it('offers no picker for an id column and shows its units text', () => {
    render(<AttributeMetadataTable datasetId="ds-1" canEdit />);

    expect(screen.queryByRole('combobox', { name: /stale/ })).not.toBeInTheDocument();
    expect(screen.getAllByText('epoch_seconds').length).toBeGreaterThan(0);
    expect(screen.getByRole('combobox', { name: /stamp/ })).toHaveValue('epoch_seconds');
  });

  it('shows Number when the units are a timestamp but the role is not temporal', () => {
    render(<AttributeMetadataTable datasetId="ds-1" canEdit />);

    expect(screen.getByRole('combobox', { name: /recoded/ })).toHaveValue('');
  });

  it('keeps a quick return to Number through the earlier refetch and rolls back on refusal', async () => {
    const first = delaySave();
    const second = delaySave();
    const { rerender } = render(<AttributeMetadataTable datasetId="ds-1" canEdit />);
    const picker = screen.getByRole('combobox', { name: /time/ });
    await userEvent.selectOptions(picker, 'Timestamp (seconds)');
    expect(picker).toHaveValue('epoch_seconds');
    mockPending = true;
    rerender(<AttributeMetadataTable datasetId="ds-1" canEdit />);
    expect(picker).toHaveFocus();
    expect(picker).toBeEnabled();
    await userEvent.selectOptions(picker, 'Number');
    expect(picker).toHaveValue('');
    expect(mutateAsync).toHaveBeenCalledTimes(1);

    timeUnits = 'epoch_seconds';
    rerender(<AttributeMetadataTable datasetId="ds-1" canEdit />);
    expect(picker).toHaveValue('');
    await act(async () => first.resolve());
    expect(mutateAsync).toHaveBeenNthCalledWith(2, { guard, attributeId: 'time', data: { units: null } });
    expect(picker).toHaveValue('');
    expect(picker).toHaveFocus();

    await act(async () => second.reject());
    expect(picker).toHaveValue('epoch_seconds');
    expect(picker).toHaveFocus();
  });

  it.each([
    ['Timestamp (seconds)', 'Number'],
    ['Timestamp (seconds)', 'Timestamp (milliseconds)', 'Number'],
  ])('keeps stored units when a refused timestamp is reversed (%s, %s)', async (...choices) => {
    const first = delaySave();
    render(<AttributeMetadataTable datasetId="ds-1" canEdit />);
    const picker = screen.getByRole('combobox', { name: /depth/ });
    for (const choice of choices) await userEvent.selectOptions(picker, choice);
    expect(picker).toHaveValue('');
    await act(async () => first.reject());
    expect(toast.error).toHaveBeenCalledOnce();
    expect(mutateAsync).toHaveBeenCalledExactlyOnceWith({
      guard, attributeId: 'depth', data: { units: 'epoch_seconds', semantic_role: 'temporal' },
    });
    expect(screen.getByText('metres')).toBeInTheDocument();
    expect(picker).toHaveValue('');
    expect(picker).toHaveFocus();
  });

  it('ignores a late refusal of the same choice and follows server changes after saving', async () => {
    const first = delaySave();
    const second = delaySave();
    const { rerender } = render(<AttributeMetadataTable datasetId="ds-1" canEdit />);
    const picker = screen.getByRole('combobox', { name: /time/ });
    await userEvent.selectOptions(picker, 'Timestamp (seconds)');
    await userEvent.selectOptions(picker, 'Timestamp (milliseconds)');
    await userEvent.selectOptions(picker, 'Timestamp (seconds)');
    await act(async () => first.reject());
    expect(picker).toHaveValue('epoch_seconds');
    expect(mutateAsync).toHaveBeenNthCalledWith(2, {
      guard, attributeId: 'time', data: { units: 'epoch_seconds', semantic_role: 'temporal' },
    });
    timeUnits = 'epoch_seconds';
    rerender(<AttributeMetadataTable datasetId="ds-1" canEdit />);
    await act(async () => second.resolve());
    timeUnits = null;
    rerender(<AttributeMetadataTable datasetId="ds-1" canEdit />);
    expect(picker).toHaveValue('');
  });

  it.each([
    { queued: 'Number', edit: false, lastFormat: null, expected: null },
    { queued: 'Number', edit: true, lastFormat: null, expected: 'feet' },
    { queued: 'Timestamp (milliseconds)', edit: true, lastFormat: null, expected: 'feet' },
    { queued: 'Number', edit: true, lastFormat: 'Timestamp (seconds)', expected: 'epoch_seconds' },
    { queued: 'Number', edit: false, lastFormat: null, expected: null, failedRead: 'epoch_seconds' },
    { queued: 'Number', edit: true, lastFormat: null, expected: 'feet', failedRead: 'feet' },
  ])('persists $expected after queuing $queued (failed read after $failedRead)', async (scenario) => {
    const { queued, edit, lastFormat, expected, failedRead } = scenario;
    const hooks = await vi.importActual<typeof import('../hooks/use-dataset')>('../hooks/use-dataset');
    useAttributes.mockImplementation(hooks.useAttributes);
    useUpdateAttribute.mockImplementation(hooks.useUpdateAttribute);
    let stored: AttributeMetadataResponse = {
      ...attribute('depth', 'integer', 'metres'), domain_type: null, user_modified_fields: [],
    };
    let release!: () => void;
    const blocked = new Promise<void>((resolve) => { release = resolve; });
    let finishUnits!: () => void;
    const editing = new Promise<void>((resolve) => { finishUnits = resolve; });
    vi.mocked(listAttributes).mockImplementation(async () => {
      if (stored.units === failedRead) throw new Error('refetch failed');
      return { attributes: [stored], total: 1 };
    });
    vi.mocked(updateAttribute).mockImplementation(async (_datasetId, _attributeId, data) => {
      await blocked;
      if (data.units === 'feet') await editing;
      stored = { ...stored, ...data };
      return stored;
    });

    render(<AttributeMetadataTable datasetId="ds-1" canEdit />);
    const picker = await screen.findByRole('combobox', { name: /depth/ });
    await userEvent.selectOptions(picker, 'Timestamp (seconds)');
    await userEvent.selectOptions(picker, queued);
    if (edit) {
      await userEvent.click(screen.getByRole('button', { name: 'metres' }));
      await userEvent.clear(screen.getByRole('textbox'));
      await userEvent.keyboard('feet{Enter}');
    }
    if (lastFormat) await userEvent.selectOptions(picker, lastFormat);
    expect(updateAttribute).toHaveBeenCalledTimes(1);
    await act(async () => release());
    if (edit) {
      await waitFor(() => expect(updateAttribute).toHaveBeenCalledTimes(2));
      if (failedRead === 'feet') {
        await waitFor(() => expect(picker).toHaveValue('epoch_seconds'));
        await userEvent.selectOptions(picker, 'Number');
      }
      await act(async () => finishUnits());
    }
    await waitFor(() => expect(stored.units).toBe(expected));
    await waitFor(() => expect(updateAttribute).toHaveBeenCalledTimes(lastFormat ? 3 : 2));
    await waitFor(() => expect(picker).toHaveValue(lastFormat ? expected : ''));
    if (expected === 'feet') expect(await screen.findByRole('button', { name: 'feet' })).toBeInTheDocument();
  });

  it('keeps a newer units draft focused through a timestamp refetch', async () => {
    const first = delaySave();
    const { rerender } = render(<AttributeMetadataTable datasetId="ds-1" canEdit />);
    await userEvent.selectOptions(screen.getByRole('combobox', { name: /depth/ }), 'Timestamp (seconds)');
    await userEvent.click(screen.getByRole('button', { name: 'metres' }));
    await userEvent.keyboard('{End} below');
    depth = { units: 'epoch_seconds', semantic_role: 'temporal' };
    rerender(<AttributeMetadataTable datasetId="ds-1" canEdit />);
    await act(async () => first.resolve());
    expect(document.activeElement).toHaveValue('metres below');
    await userEvent.keyboard('{Enter}');
    expect(mutateAsync).toHaveBeenLastCalledWith({ guard, attributeId: 'depth', data: { units: 'metres below' } });
  });

  it('does not clear newly refetched free-text units on a queued reversal', async () => {
    const first = delaySave();
    const { rerender } = render(<AttributeMetadataTable datasetId="ds-1" canEdit />);
    const picker = screen.getByRole('combobox', { name: /depth/ });
    await userEvent.selectOptions(picker, 'Timestamp (seconds)');
    await userEvent.selectOptions(picker, 'Number');
    depth = { units: 'feet', semantic_role: 'temporal' };
    rerender(<AttributeMetadataTable datasetId="ds-1" canEdit />);
    await act(async () => first.resolve());
    expect(mutateAsync).toHaveBeenCalledTimes(1);
    expect(screen.getByText('feet')).toBeInTheDocument();
  });

  it('keeps a refused units draft available while trying a timestamp', async () => {
    mutateAsync.mockRejectedValueOnce(new Error('refused'));
    const pending = delaySave();
    render(<AttributeMetadataTable datasetId="ds-1" canEdit />);
    await userEvent.click(screen.getByRole('button', { name: 'metres' }));
    await userEvent.keyboard('{End} below{Enter}');
    const picker = screen.getByRole('combobox', { name: /depth/ });
    await userEvent.selectOptions(picker, 'Timestamp (seconds)');
    expect(picker).toHaveValue('epoch_seconds');
    expect(screen.getByRole('textbox')).toHaveValue('metres below');
    await act(async () => pending.reject());
    expect(picker).toHaveValue('');
    expect(screen.getByRole('textbox')).toHaveValue('metres below');
  });

  it.each(['dataset', 'unmount'])('drops a queued reversal after %s change', async (change) => {
    const pending = delaySave();
    const { rerender, unmount } = render(<AttributeMetadataTable datasetId="ds-1" canEdit />);
    const picker = screen.getByRole('combobox', { name: /time/ });
    await userEvent.selectOptions(picker, 'Timestamp (milliseconds)');
    expect(picker).toHaveValue('epoch_milliseconds');
    expect(screen.getByRole('combobox', { name: /depth/ })).toHaveValue('');
    await userEvent.selectOptions(picker, 'Number');
    if (change === 'dataset') {
      rerender(<AttributeMetadataTable datasetId="ds-2" canEdit />);
      expect(screen.getByRole('combobox', { name: /time/ })).toHaveValue('');
    } else {
      unmount();
    }
    await act(async () => pending.resolve());
    expect(mutateAsync).toHaveBeenCalledTimes(1);
  });
});

describe('AttributeMetadataTable column roles', () => {
  it('translates a known role and prints an unknown one as stored', () => {
    depth = { units: null, semantic_role: 'bespoke' };
    render(<AttributeMetadataTable datasetId="ds-1" canEdit={false} />);

    expect(screen.getByText('Identifier')).toBeInTheDocument();
    expect(screen.getByText('bespoke')).toBeInTheDocument();
    expect(screen.queryByText('identifier')).not.toBeInTheDocument();
  });
});
