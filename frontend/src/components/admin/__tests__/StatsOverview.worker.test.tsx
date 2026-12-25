/** The system status card includes the background worker. */
import { render, screen } from '@/test/test-utils';
import { StatsOverview } from '../StatsOverview';

const infrastructure = vi.hoisted(() => ({ worker: { status: 'ok', latency_ms: 1 } }));
vi.mock('@/hooks/use-admin', () => ({
  useCatalogStats: () => ({
    data: {
      total_datasets: 0, recent_additions: 0, total_storage_bytes: 0,
      datasets_by_geometry_type: {}, datasets_by_visibility: {},
    },
  }),
  useInfrastructure: () => ({
    data: {
      config: {
        storage_provider: 'local', cache_provider: 'redis', database_type: 'docker-compose',
        tile_cache: 'cdn', tile_cache_ttl: 300, cdn_configured: false,
      },
      health: { database: { status: 'ok', latency_ms: 1 }, worker: infrastructure.worker },
      oidc_providers: {},
    },
    refetch: vi.fn(),
  }),
}));
vi.mock('@/components/admin/AIStatusCard', () => ({ AIStatusCard: () => null }));

it('does not call the system operational while no worker runs', () => {
  infrastructure.worker = { status: 'stopped', latency_ms: 1 };
  render(<StatsOverview />);

  expect(screen.queryByText('All Systems Operational')).not.toBeInTheDocument();
  expect(screen.getByText('Background worker')).toBeInTheDocument();
  expect(screen.getByText(/Not running: imports and other jobs wait/)).toBeInTheDocument();
});

it('says the status is unknown when the worker could not be checked', () => {
  infrastructure.worker = { status: 'error', latency_ms: 1 };
  render(<StatsOverview />);

  expect(screen.getByText(/Status unknown/)).toBeInTheDocument();
  expect(screen.queryByText(/Not running/)).not.toBeInTheDocument();
});

it('lists a running worker as healthy', () => {
  infrastructure.worker = { status: 'ok', latency_ms: 1 };
  render(<StatsOverview />);

  expect(screen.getByText('All Systems Operational')).toBeInTheDocument();
  expect(screen.getByText('Background worker')).toBeInTheDocument();
});
