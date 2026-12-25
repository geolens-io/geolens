/** An empty job list says whether filters caused it, and offers Clear only then. */
import { render, screen } from '@/test/test-utils';
import { JobList } from '../JobList';

vi.mock('@/hooks/use-admin', () => ({
  useAdminJobs: () => ({ data: { jobs: [], total: 0 }, isLoading: false, error: null, refetch: vi.fn() }),
  useUserNames: () => ({ data: [] }),
  useRetryAdminJob: () => ({ mutate: vi.fn(), isPending: false }),
  useCancelAdminJob: () => ({ mutate: vi.fn(), isPending: false }),
}));

it('offers no Clear while no filter is set', () => {
  render(<JobList />, { route: '/admin/jobs' });

  expect(screen.getByText('No jobs found', { selector: 'p' })).toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Clear' })).toBeDisabled();
});

it('blames the filters when one is set', () => {
  render(<JobList />, { route: '/admin/jobs?status=failed' });

  expect(screen.getByText('No jobs match these filters', { selector: 'p' })).toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Clear' })).toBeEnabled();
});
