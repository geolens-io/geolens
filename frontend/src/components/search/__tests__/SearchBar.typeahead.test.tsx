import userEvent from '@testing-library/user-event';
import { useLocation } from 'react-router';
import { fireEvent, render, screen, waitFor } from '@/test/test-utils';
import { useSearchStore } from '@/stores/search-store';
import { SearchBar } from '../SearchBar';

const search = vi.hoisted(() => vi.fn());
vi.mock('@/api/search', () => ({ searchDatasets: search }));

function Path() {
  return <span>{useLocation().pathname}</span>;
}

beforeEach(() => {
  useSearchStore.setState({ q: '' });
  search.mockResolvedValue({ features: [
    { id: 'one', properties: { title: 'Park' } },
    { id: 'two', properties: { title: 'Parkland' } },
  ] });
});

function expectClosed(input: HTMLElement) {
  expect(input).toHaveAttribute('aria-expanded', 'false');
  expect(input).not.toHaveAttribute('aria-controls');
  expect(input).not.toHaveAttribute('aria-activedescendant');
  expect(screen.queryByRole('listbox')).toBeNull();
}

it('keeps focus in the input while navigating real options and supports Tab and Escape', async () => {
  const user = userEvent.setup();
  render(<><SearchBar /><Path /></>);
  const input = screen.getByRole('combobox');
  await user.type(input, 'park');
  expectClosed(input);
  const list = await screen.findByRole('listbox');
  expect(input).toHaveAttribute('aria-expanded', 'true');
  expect(input).toHaveAttribute('aria-controls', list.id);
  for (const option of screen.getAllByRole('option')) expect(option.tabIndex).toBe(-1);
  await user.keyboard('{ArrowDown}');
  expect(input).toHaveFocus();
  expect(input).toHaveAttribute('aria-activedescendant', screen.getByRole('option', { name: 'Park' }).id);
  await user.keyboard('{Escape}');
  expectClosed(input);
  await user.type(input, 's');
  await screen.findByRole('listbox');
  await user.tab();
  expectClosed(input);
  expect(screen.getByRole('button', { name: 'Clear search' })).toHaveFocus();
  await user.tab({ shift: true });
  await screen.findByRole('listbox');
  await user.keyboard('{ArrowUp}{Enter}');
  expect(screen.getByText('/datasets/two')).toBeVisible();
  expectClosed(input);
});

it('clears stale options while debouncing and announces empty and failed searches', async () => {
  const user = userEvent.setup();
  render(<SearchBar />);
  const input = screen.getByRole('combobox');
  await user.type(input, 'park');
  await screen.findByRole('option', { name: 'Park' });
  await user.keyboard('{ArrowDown}');
  search.mockResolvedValueOnce({ features: [] });
  await user.type(input, 'x');
  expectClosed(input);
  const status = screen.getByRole('status');
  await waitFor(() => expect(status).toHaveTextContent('Searching...'));
  await waitFor(() => expect(status).toHaveTextContent('No search suggestions found'));
  expect(status).toBeInTheDocument();
  expectClosed(input);
  search.mockResolvedValueOnce({ features: [] });
  await user.type(input, 'y');
  await waitFor(() => expect(status).toHaveTextContent('Searching...'));
  await waitFor(() => expect(status).toHaveTextContent('No search suggestions found'));
  expect(status).toBeInTheDocument();
  expectClosed(input);
  search.mockRejectedValueOnce(new Error('offline'));
  await user.type(input, 'z');
  await waitFor(() => expect(status).toHaveTextContent('Failed to load results'));
  expectClosed(input);
  await user.keyboard('{Escape}');
  expect(screen.queryByText('Failed to load results')).toBeNull();
});

it('keeps the suggestions closed after Enter until the text changes', async () => {
  const user = userEvent.setup();
  render(<SearchBar />);
  const input = screen.getByRole('combobox');
  search.mockClear();
  await user.type(input, 'park{Enter}');
  await waitFor(() => expect(useSearchStore.getState().q).toBe('park'));
  expectClosed(input);
  expect(search).not.toHaveBeenCalled();

  await user.type(input, 's');
  await screen.findByRole('listbox');
  await user.keyboard('{Enter}');
  expectClosed(input);
});

it('accepts click activation without requiring a pointer press', async () => {
  const user = userEvent.setup();
  render(<><SearchBar /><Path /></>);
  await user.type(screen.getByRole('combobox'), 'park');
  fireEvent.click(await screen.findByRole('option', { name: 'Park' }));
  expect(screen.getByText('/datasets/one')).toBeVisible();
});
