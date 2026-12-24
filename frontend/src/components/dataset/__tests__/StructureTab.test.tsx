import { render, screen } from '@/test/test-utils';
import { StructureTab } from '../tabs/StructureTab';

vi.mock('@/components/dataset/AttributeMetadataTable', () => ({
  AttributeMetadataTable: ({ canEdit }: { canEdit: boolean }) => (
    <div data-testid="attribute-metadata-table" data-can-edit={String(canEdit)} />
  ),
}));
vi.mock('@/components/dataset/SchemaEditor', () => ({
  SchemaEditor: () => null,
}));

const defaultProps = {
  datasetId: 'ds-1',
  canEdit: false,
  canEditColumns: false,
  columnInfo: [{ name: 'col1', type: 'text' }],
  capability: { editable: false, reason: 'read-only' } as never,
};

describe('StructureTab', () => {
  it('renders attribute metadata table', () => {
    render(<StructureTab {...defaultProps} />);

    expect(screen.getByTestId('attribute-metadata-table')).toBeInTheDocument();
  });

  it('does not render data preview (moved to Data tab)', () => {
    render(<StructureTab {...defaultProps} />);

    expect(screen.queryByTestId('attribute-table')).not.toBeInTheDocument();
  });

  it('uses a level-two title and places the edit control in the card action slot', () => {
    render(
      <StructureTab
        {...defaultProps}
        canEdit
        canEditColumns
        capability={{ editable: true } as never}
      />,
    );

    expect(
      screen.getByRole('heading', { level: 2, name: 'Attribute Metadata' }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole('button', { name: 'Manage Columns' }).closest('[data-slot="card-action"]'),
    ).toBeInTheDocument();
  });

  it('keeps field metadata editable when the deployment turns column editing off', () => {
    render(<StructureTab {...defaultProps} canEdit capability={{ editable: true } as never} />);

    expect(screen.getByTestId('attribute-metadata-table')).toHaveAttribute('data-can-edit', 'true');
    expect(screen.queryByRole('button', { name: 'Manage Columns' })).not.toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent('Adding and removing columns is turned off');
  });
});
