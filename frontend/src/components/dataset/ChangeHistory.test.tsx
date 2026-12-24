import userEvent from '@testing-library/user-event';
import { render, screen, within } from '@/test/test-utils';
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

  it('says retention was paused because the replacement data has expired rows', () => {
    renderEdit({
      retention: null,
      retention_cleared: { column: 'seen_at', days: 30, reason: 'retention_replacement_expired' },
    });
    expect(
      screen.getByText('Retention paused: the replacement data has rows older than the retention window'),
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

  function renderAction(action: string, details: Record<string, unknown>) {
    vi.mocked(useDatasetHistory).mockReturnValue({
      data: {
        logs: [{ id: 'log-3', action, username: 'ada', created_at: '2026-10-10T12:00:00Z', details }],
      },
      isLoading: false,
      isError: false,
    } as unknown as ReturnType<typeof useDatasetHistory>);
    render(<ChangeHistory datasetId="dataset-1" />);
  }

  it('shows only the format for an export, never the other detail values', () => {
    renderAction('dataset.export', {
      format: 'gpkg',
      bbox: null,
      where: 'secret=1',
      target_crs: 'https://example.test/crs',
    });

    expect(screen.getByText('Format: GPKG')).toBeInTheDocument();
    expect(screen.queryByText(/bbox|target/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/example\.test|secret/)).not.toBeInTheDocument();
  });

  it('reads out old and new values in plain words, marking empty, missing and cut values', () => {
    vi.mocked(useDatasetHistory).mockReturnValue({
      data: {
        logs: [
          {
            id: 'log-4',
            action: 'feature.update',
            username: 'ada',
            created_at: '2026-10-10T12:00:00Z',
            details: { gid: 7, property_fields: ['note', 'status', 'text'] },
            property_values: {
              changes: [
                { field: 'note', old: '', new: null, old_cut: false, new_cut: false },
                { field: 'status', old: 'pending', new: 'approved', old_cut: false, new_cut: false },
                { field: 'text', old: 'short', new: 'long', old_cut: false, new_cut: true },
              ],
              omitted: ['a', 'b'],
            },
          },
        ],
      },
      isLoading: false,
      isError: false,
    } as unknown as ReturnType<typeof useDatasetHistory>);
    render(<ChangeHistory datasetId="dataset-1" />);

    const list = screen.getByRole('list', { name: 'Changed values' });
    expect(list).toHaveTextContent('status changed from “pending” to “approved”');
    expect(list).toHaveTextContent('note changed from (empty) to (no value)');
    expect(list).toHaveTextContent('text changed from “short” to “long…” (cut short)');
    expect(list).toHaveTextContent('2 more changed properties were not recorded');
  });

  it('shortens a long value and keeps the full kept text behind a disclosure', async () => {
    const long = `${'é'.repeat(300)}end`;
    vi.mocked(useDatasetHistory).mockReturnValue({
      data: {
        logs: [
          {
            id: 'log-5',
            action: 'feature.update',
            username: 'ada',
            created_at: '2026-10-10T12:00:00Z',
            details: { gid: 7 },
            property_values: {
              changes: [{ field: 'note', old: 'a', new: long, old_cut: false, new_cut: true }],
            },
          },
        ],
      },
      isLoading: false,
      isError: false,
    } as unknown as ReturnType<typeof useDatasetHistory>);
    const user = userEvent.setup();
    render(<ChangeHistory datasetId="dataset-1" />);

    const item = screen.getByRole('listitem');
    const toggle = within(item).getByText('Show full values');
    const disclosure = toggle.closest('details');
    expect(disclosure).not.toHaveAttribute('open');
    expect(item.childNodes[0].textContent).toBe(
      `note changed from “a” to “${'é'.repeat(120)}……” (cut short)`,
    );
    await user.click(toggle);
    expect(disclosure).toHaveAttribute('open');
    expect(disclosure).toHaveTextContent(`note changed from “a” to “${long}…” (cut short)`);
  });

  it('keeps line breaks and repeated spaces in a changed value', () => {
    vi.mocked(useDatasetHistory).mockReturnValue({
      data: {
        logs: [
          {
            id: 'log-6',
            action: 'feature.update',
            username: 'ada',
            created_at: '2026-10-10T12:00:00Z',
            details: { gid: 7 },
            property_values: {
              changes: [{ field: 'note', old: 'a  b', new: 'a\nb', old_cut: false, new_cut: false }],
            },
          },
        ],
      },
      isLoading: false,
      isError: false,
    } as unknown as ReturnType<typeof useDatasetHistory>);
    render(<ChangeHistory datasetId="dataset-1" />);

    expect(screen.getByRole('list', { name: 'Changed values' })).toHaveClass('whitespace-pre-wrap');
  });

  it('shows no value list when the entry carries none', () => {
    renderAction('feature.update', { gid: 7, property_fields: ['status'] });
    expect(screen.queryByRole('list', { name: 'Changed values' })).not.toBeInTheDocument();
  });

  it('lists only the populated keys, without values, for other events', () => {
    renderAction('dataset.download_cog', { range: 'bytes=0-9', bbox: null, target_crs: '', url: 'https://x.test/a' });

    expect(screen.getByText('Range, url')).toBeInTheDocument();
    expect(screen.queryByText(/x\.test/)).not.toBeInTheDocument();
  });
});
