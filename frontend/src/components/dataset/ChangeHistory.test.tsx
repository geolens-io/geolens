import { render, screen } from '@/test/test-utils';
import { useDatasetHistory } from '@/components/dataset/hooks/use-dataset';
import { ChangeHistory } from '@/components/dataset/ChangeHistory';

vi.mock('@/components/dataset/hooks/use-dataset', () => ({
  useDatasetHistory: vi.fn(),
}));

describe('ChangeHistory', () => {
  it('labels an ownership transfer', () => {
    vi.mocked(useDatasetHistory).mockReturnValue({
      data: {
        logs: [
          {
            id: 'log-1',
            action: 'dataset.transfer_owner',
            username: 'admin',
            created_at: '2026-10-10T12:00:00Z',
            details: { previous_owner_id: 'a', new_owner_id: 'b' },
          },
        ],
      },
      isLoading: false,
      isError: false,
    } as unknown as ReturnType<typeof useDatasetHistory>);

    render(<ChangeHistory datasetId="dataset-1" />);

    expect(screen.getByText('Owner changed')).toBeInTheDocument();
  });

  function renderEdit(details: Record<string, unknown>) {
    vi.mocked(useDatasetHistory).mockReturnValue({
      data: {
        logs: [
          {
            id: 'log-2',
            action: 'metadata.edit',
            username: null,
            created_at: '2026-10-10T12:00:00Z',
            details,
          },
        ],
      },
      isLoading: false,
      isError: false,
    } as unknown as ReturnType<typeof useDatasetHistory>);
    render(<ChangeHistory datasetId="dataset-1" />);
  }

  it('says retention was turned off because the column is missing', () => {
    renderEdit({
      retention: null,
      retention_cleared: { column: 'seen_at', days: 30, reason: 'retention_column_missing' },
    });
    expect(screen.getByText('Retention turned off: the column seen_at is missing')).toBeInTheDocument();
  });

  it('says retention was turned off because the column is no longer temporal', () => {
    renderEdit({
      retention: null,
      retention_cleared: { column: 'seen_at', days: 30, reason: 'retention_column_not_temporal' },
    });
    expect(
      screen.getByText('Retention turned off: the column seen_at is no longer a date or timestamp'),
    ).toBeInTheDocument();
  });

  it('names the column for an unknown retention reason', () => {
    renderEdit({ retention: null, retention_cleared: { column: 'seen_at', days: 30, reason: 'new_code' } });
    expect(
      screen.getByText('Retention turned off: the column seen_at can no longer be used'),
    ).toBeInTheDocument();
  });

  it('falls back to the changed-fields line for a malformed retention detail', () => {
    renderEdit({ retention: null, retention_cleared: { days: 30 } });
    expect(screen.getByText('Changed: retention, retention_cleared')).toBeInTheDocument();
  });

  it('lists the changed fields for an ordinary metadata edit', () => {
    renderEdit({ title: 'x', description: 'y' });
    expect(screen.getByText('Changed: title, description')).toBeInTheDocument();
  });
});
