import { beforeEach, describe, expect, it, vi } from 'vitest';
import userEvent from '@testing-library/user-event';
import { render, screen } from '@/test/test-utils';
import { AttributeMetadataTable } from '../AttributeMetadataTable';

const mutateAsync = vi.fn().mockResolvedValue({});
let mockPending = false;
beforeEach(() => {
  mutateAsync.mockClear();
  mockPending = false;
});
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

vi.mock('@/components/dataset/hooks/use-dataset', () => ({
  useAttributes: () => ({
    isLoading: false,
    data: {
      attributes: [
        attribute('time', 'bigint'),
        attribute('mag', 'double precision'),
        { ...attribute('stamp', 'bigint', 'epoch_seconds'), semantic_role: 'temporal' },
        { ...attribute('stale', 'bigint', 'epoch_seconds'), semantic_role: 'identifier' },
        { ...attribute('recoded', 'bigint', 'epoch_seconds'), semantic_role: 'measure' },
        attribute('depth', 'integer', 'metres'),
      ],
      total: 6,
    },
  }),
  useUpdateAttribute: () => ({ mutateAsync, isPending: mockPending }),
}));

describe('AttributeMetadataTable timestamp picker', () => {
  it('offers the timestamp choice for an integer column only and saves unit and role', async () => {
    render(<AttributeMetadataTable datasetId="ds-1" canEdit />);

    expect(screen.queryByRole('combobox', { name: /mag/ })).not.toBeInTheDocument();
    await userEvent.selectOptions(
      screen.getByRole('combobox', { name: /time/ }),
      'Timestamp (milliseconds)',
    );

    expect(mutateAsync).toHaveBeenCalledWith({
      attributeId: 'time',
      data: { units: 'epoch_milliseconds', semantic_role: 'temporal' },
    });
  });

  it('switching back to Number clears only the epoch unit, not the role', async () => {
    render(<AttributeMetadataTable datasetId="ds-1" canEdit />);

    await userEvent.selectOptions(screen.getByRole('combobox', { name: /stamp/ }), 'Number');

    expect(mutateAsync).toHaveBeenCalledWith({ attributeId: 'stamp', data: { units: null } });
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

  it('keeps the picker enabled and focused while a save is pending', async () => {
    mockPending = true;
    render(<AttributeMetadataTable datasetId="ds-1" canEdit />);

    const picker = screen.getByRole('combobox', { name: /stamp/ });
    picker.focus();

    expect(picker).toBeEnabled();
    expect(picker).toHaveFocus();
  });
});
