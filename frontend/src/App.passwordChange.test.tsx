import type { ReactElement, ReactNode } from 'react';
import { render, screen } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router';
import { useAuthStore } from '@/stores/auth-store';
import type { UserResponse } from '@/types/api';

vi.mock('@/components/auth/SessionExpiredDialog', () => ({ SessionExpiredDialog: () => null }));
vi.mock('@/components/auth/SessionRestoreNotice', () => ({ SessionRestoreNotice: () => null }));
vi.mock('@/components/analysis/AnalysisJobWatcher', () => ({ AnalysisJobWatcher: () => null }));

import { appRoutes } from './App';

// The layout route every page renders inside.
const rootLayout = (appRoutes as ReactElement<{ element: ReactNode }>).props.element;

function LocationProbe() {
  const { pathname, state } = useLocation();
  return <output>{`${pathname} from ${(state as { from?: string } | null)?.from ?? ''}`}</output>;
}

function renderAt(path: string) {
  render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route element={rootLayout}>
          <Route path="/maps" element={<div>MAPS PAGE</div>} />
          <Route path="/change-password" element={<LocationProbe />} />
        </Route>
      </Routes>
    </MemoryRouter>,
  );
}

function signIn(mustChange: boolean) {
  useAuthStore.setState({
    token: 'token',
    user: { id: 'u1', username: 'admin', roles: ['admin'], must_change_password: mustChange } as UserResponse,
  });
}

describe('first sign-in password change gate', () => {
  afterEach(() => useAuthStore.setState({ token: null, user: null }));

  it('sends a user who must change their password to the change page', () => {
    signIn(true);
    renderAt('/maps?view=grid');

    expect(screen.getByRole('status')).toHaveTextContent('/change-password from /maps?view=grid');
    expect(screen.queryByText('MAPS PAGE')).not.toBeInTheDocument();
  });

  it('leaves everyone else where they are', () => {
    signIn(false);
    renderAt('/maps');

    expect(screen.getByText('MAPS PAGE')).toBeInTheDocument();
  });
});
