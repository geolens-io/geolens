import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { createBrowserRouter, RouterProvider, useLocation } from 'react-router';
import { SignInLink } from '../SignInLink';

function From() {
  return <p>from {(useLocation().state as { from?: string } | null)?.from}</p>;
}

it('comes back to the address at the press, filters and tab included', async () => {
  window.history.replaceState({}, '', '/datasets/abc');
  render(
    <RouterProvider
      router={createBrowserRouter([
        { path: '/login', element: <From /> },
        { path: '*', element: <SignInLink>Sign in</SignInLink> },
      ])}
    />,
  );
  // The catalog and the dataset page write their state past the router.
  window.history.replaceState(window.history.state, '', '/datasets/abc?q=roads#data');

  await userEvent.click(screen.getByRole('link', { name: 'Sign in' }));

  expect(await screen.findByText('from /datasets/abc?q=roads#data')).toBeInTheDocument();
});
