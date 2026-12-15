import userEvent from '@testing-library/user-event';
import { changeTestLanguage } from '@/test/i18n';
import { render, screen } from '@/test/test-utils';
import { RegisterForm } from '../RegisterForm';

const mockBulkRegister = vi.fn();

vi.mock('@/components/import/hooks/use-ingest', () => ({
  useDiscoverTables: () => ({
    data: {
      tables: [
        { table_name: 'parcels', kind: 'table', geometry_type: 'Polygon', srid: 4326, estimated_rows: 10 },
        { table_name: 'parcel_view', kind: 'view', geometry_type: 'Polygon', srid: 4326, estimated_rows: null },
        { table_name: 'flat_view', kind: 'view', geometry_type: null, srid: null, estimated_rows: null, refusal_reason: 'source_view_gid_missing' },
      ],
    },
    isLoading: false,
    error: null,
  }),
  useDatasetCountHint: () => ({ data: undefined }),
  useBulkRegister: () => ({ mutateAsync: mockBulkRegister, isPending: false }),
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, options?: { table?: string }) =>
      options?.table ? `${key}:${options.table}` : key,
    i18n: { language: 'en' },
  }),
}));

vi.mock('@/hooks/use-settings', () => ({
  useCanSetPublicVisibility: () => true,
}));

async function registerParcels() {
  const user = userEvent.setup();
  render(<RegisterForm />);
  await user.click(screen.getByText('parcels'));
  await user.click(screen.getByRole('button', { name: 'register.registerButton' }));
}

describe('RegisterForm results', () => {
  afterEach(() => changeTestLanguage('en'));

  it('translates a shared quota refusal returned inside a batch', async () => {
    await changeTestLanguage('es');
    mockBulkRegister.mockResolvedValue({
      results: [
        { table_name: 'parcels', status: 'error', error: 'Dataset quota exceeded', refusal_code: null },
      ],
    });

    await registerParcels();

    expect(await screen.findByText('Se superaría el límite compartido de conjuntos de datos.')).toBeInTheDocument();
    expect(screen.queryByText('Dataset quota exceeded')).not.toBeInTheDocument();
  });

  it('shows the localized sentence for a repeated gid refusal', async () => {
    mockBulkRegister.mockResolvedValue({
      results: [
        {
          table_name: 'parcels',
          status: 'error',
          error: "'parcels' cannot be registered. Some of its rows share a gid.",
          refusal_code: 'source_gid_repeated',
        },
      ],
    });

    await registerParcels();

    expect(await screen.findByText('register.failure.source_gid_repeated:parcels')).toBeInTheDocument();
    expect(screen.queryByText(/Some of its rows share a gid/)).not.toBeInTheDocument();
  });

  it('shows the server text for a refusal without a code', async () => {
    mockBulkRegister.mockResolvedValue({
      results: [
        {
          table_name: 'parcels',
          status: 'error',
          error: "Table 'parcels' cannot be registered. Its gid is not unique.",
          refusal_code: null,
        },
      ],
    });

    await registerParcels();

    expect(
      await screen.findByText("Table 'parcels' cannot be registered. Its gid is not unique."),
    ).toBeInTheDocument();
  });

  it('shows the translated sentence for a code with the table name', async () => {
    mockBulkRegister.mockResolvedValue({
      results: [
        {
          table_name: 'parcels',
          status: 'error',
          error: "Table 'parcels' is already registered as a dataset.",
          refusal_code: 'source_table_registered',
        },
      ],
    });

    await registerParcels();

    expect(await screen.findByText('register.failure.source_table_registered:parcels')).toBeInTheDocument();
  });

  it('shows the server text for a code it has no sentence for', async () => {
    mockBulkRegister.mockResolvedValue({
      results: [
        {
          table_name: 'parcels',
          status: 'error',
          error: 'A refusal this form does not know.',
          refusal_code: 'source_from_a_later_release',
        },
      ],
    });

    await registerParcels();

    expect(await screen.findByText('A refusal this form does not know.')).toBeInTheDocument();
  });

  it('follows the sentence for a failed step with the server text', async () => {
    mockBulkRegister.mockResolvedValue({
      results: [
        {
          table_name: 'parcels',
          status: 'error',
          error: "Failed to add a gid column to 'parcels'.",
          refusal_code: 'source_prepare_failed',
        },
      ],
    });

    await registerParcels();

    expect(
      await screen.findByText(
        "register.failure.source_prepare_failed:parcels Failed to add a gid column to 'parcels'.",
      ),
    ).toBeInTheDocument();
  });

  it('marks a view in the table list', () => {
    render(<RegisterForm />);

    expect(screen.getAllByText('register.kind.view')).toHaveLength(2);
  });

  it('follows a sentence that omits an example with the server text', async () => {
    mockBulkRegister.mockResolvedValue({
      results: [
        {
          table_name: 'parcels',
          status: 'error',
          error: "Table 'parcels' stores geometry in a column named 'wkb_geometry'.",
          refusal_code: 'source_geometry_misnamed',
        },
      ],
    });

    await registerParcels();

    expect(
      await screen.findByText(
        "register.failure.source_geometry_misnamed:parcels Table 'parcels' stores geometry in a column named 'wkb_geometry'.",
      ),
    ).toBeInTheDocument();
  });

  it('explains a discovery refusal on a view with the table named', async () => {
    const user = userEvent.setup();
    render(<RegisterForm />);
    await user.click(screen.getByText('flat_view'));

    expect(screen.getByRole('alert')).toHaveTextContent(
      'register.failure.source_view_gid_missing:flat_view',
    );
  });
});
