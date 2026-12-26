/** An empty job list says whether filters caused it, and offers Clear only then. */
import { render, screen } from '@/test/test-utils';
import userEvent from '@testing-library/user-event';
import { useLocation } from 'react-router';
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
  expect(screen.getByRole('button', { name: 'Clear' })).toHaveAttribute('aria-disabled', 'true');
});

it('does nothing when Clear is used without a filter', async () => {
  // Any navigation gives the location a new key, and the list then starts at page one.
  const Visit = () => <output data-testid="visit">{useLocation().key}</output>;
  const user = userEvent.setup();
  render(<><JobList /><Visit /></>, { route: '/admin/jobs' });
  const before = screen.getByTestId('visit').textContent;

  screen.getByRole('button', { name: 'Clear' }).focus();
  await user.keyboard('{Enter}');
  expect(screen.getByTestId('visit')).toHaveTextContent(before!);
});

it('blames the filters when one is set', () => {
  render(<JobList />, { route: '/admin/jobs?status=failed' });

  expect(screen.getByText('No jobs match these filters', { selector: 'p' })).toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Clear' })).toHaveAttribute('aria-disabled', 'false');
});

it('keeps the keyboard focus on Clear after it is used', async () => {
  const user = userEvent.setup();
  render(<JobList />, { route: '/admin/jobs?status=failed' });
  const clear = screen.getByRole('button', { name: 'Clear' });

  clear.focus();
  await user.keyboard('{Enter}');
  expect(clear).toHaveAttribute('aria-disabled', 'true');
  expect(clear).toHaveFocus();
  expect(clear).toBeEnabled();
});
