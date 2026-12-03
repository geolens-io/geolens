import userEvent from '@testing-library/user-event';
import { render, screen } from '@/test/test-utils';
import { RegisterForm } from '../RegisterForm';

const mockBulkRegister = vi.fn();

vi.mock('@/components/import/hooks/use-ingest', () => ({
  useDiscoverTables: () => ({
    data: {
      tables: [{ table_name: 'parcels', geometry_type: 'Polygon', srid: 4326, estimated_rows: 10 }],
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

    expect(await screen.findByText('register.repeatedGidFailure:parcels')).toBeInTheDocument();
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
});
