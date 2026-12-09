import { render, screen } from '@/test/test-utils';
import { useDatasetHistory } from '@/components/dataset/hooks/use-dataset';
import { ChangeHistory } from '@/components/dataset/ChangeHistory';

vi.mock('@/components/dataset/hooks/use-dataset', () => ({
  useDatasetHistory: vi.fn(),
}));

function logs(...actions: string[]) {
  vi.mocked(useDatasetHistory).mockReturnValue({
    data: {
      logs: actions.map((action, i) => ({
        id: `log-${i}`,
        action,
        username: 'ada',
        created_at: '2026-12-01T10:00:00Z',
        details: null,
      })),
    },
    isLoading: false,
    isError: false,
  } as unknown as ReturnType<typeof useDatasetHistory>);
}

describe('ChangeHistory', () => {
  it('shows readable labels for dataset events instead of raw identifiers', () => {
    logs('refresh.succeeded', 'reupload.commit', 'feature.bulk_insert', 'layer.rename_column', 'attribute.reset');
    render(<ChangeHistory datasetId="d1" />);

    expect(screen.getByText('Refresh succeeded')).toBeInTheDocument();
    expect(screen.getByText('Data replaced')).toBeInTheDocument();
    expect(screen.getByText('Features added in bulk')).toBeInTheDocument();
    expect(screen.getByText('Column renamed')).toBeInTheDocument();
    expect(screen.getByText('Attribute metadata reset')).toBeInTheDocument();
  });

  it('humanizes an event it has no label for', () => {
    logs('widget.some_new_thing');
    render(<ChangeHistory datasetId="d1" />);

    expect(screen.getByText('Widget some new thing')).toBeInTheDocument();
  });
});
