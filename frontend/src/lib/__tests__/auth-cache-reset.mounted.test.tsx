import { keepPreviousData, QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query';
import { act, render, screen } from '@testing-library/react';
import { useAuthStore } from '@/stores/auth-store';
import type { UserResponse } from '@/types/api';
import { wireAuthCacheReset } from '../auth-cache-reset';

const initialAuthState = useAuthStore.getState();
let unsubscribe: () => void;

/** Reads nothing from the auth store, so a sign-out doesn't make it render. */
function Page({ queryFn, page = 1 }: { queryFn: (page: number) => Promise<string>; page?: number }) {
  const { data } = useQuery({
    queryKey: ['list', page],
    queryFn: () => queryFn(page),
    placeholderData: keepPreviousData,
    staleTime: Infinity,
    retry: false,
  });
  return <p>{data ?? 'loading'}</p>;
}

function setUp() {
  const client = new QueryClient();
  useAuthStore.setState({ token: 't1', user: { id: 'user-1' } as UserResponse });
  unsubscribe = wireAuthCacheReset(client);
  return (page: React.ReactNode) => <QueryClientProvider client={client}>{page}</QueryClientProvider>;
}

const signOut = () => useAuthStore.setState({ token: null, user: null });
const never = () => new Promise<string>(() => {});

afterEach(() => {
  unsubscribe();
  useAuthStore.setState(initialAuthState, true);
});

it('asks again for a mounted page whose request was running when the session ended', async () => {
  const queryFn = vi.fn().mockImplementationOnce(never).mockResolvedValue('public list');
  const wrap = setUp();
  render(wrap(<Page queryFn={queryFn} />));
  act(signOut);
  expect(await screen.findByText('public list')).toBeInTheDocument();
  expect(queryFn).toHaveBeenCalledTimes(2);
});

it('takes the old account’s data off a mounted page before the new answer arrives', async () => {
  const queryFn = vi.fn().mockResolvedValueOnce('private list').mockImplementation(never);
  const wrap = setUp();
  render(wrap(<Page queryFn={queryFn} />));
  await screen.findByText('private list');
  act(signOut);
  expect(await screen.findByText('loading')).toBeInTheDocument();
});

it('drops the old account’s data that a page shows as a placeholder, also when it renders again', async () => {
  const queryFn = vi.fn().mockResolvedValueOnce('private list').mockImplementation(never);
  const wrap = setUp();
  const { rerender } = render(wrap(<Page queryFn={queryFn} />));
  await screen.findByText('private list');
  rerender(wrap(<Page queryFn={queryFn} page={2} />));
  expect(screen.getByText('private list')).toBeInTheDocument();
  act(signOut);
  expect(await screen.findByText('loading')).toBeInTheDocument();
  rerender(wrap(<Page queryFn={queryFn} page={2} />));
  expect(screen.getByText('loading')).toBeInTheDocument();
});

it('sends nothing for a page that the sign-out takes away', async () => {
  const queryFn = vi.fn().mockResolvedValue('private list');
  const SignedInOnly = () => (useAuthStore((s) => s.token) ? <Page queryFn={queryFn} /> : <p>signed out</p>);
  const wrap = setUp();
  render(wrap(<SignedInOnly />));
  await screen.findByText('private list');
  act(signOut);
  await screen.findByText('signed out');
  await act(() => new Promise((resolve) => setTimeout(resolve, 5))); // test-wait: the restart runs in a timer
  expect(queryFn).toHaveBeenCalledTimes(1);
});
