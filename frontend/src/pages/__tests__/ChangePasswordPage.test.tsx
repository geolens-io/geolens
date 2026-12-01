import { render, screen, waitFor } from '@/test/test-utils';
import { MemoryRouter, Routes, Route } from 'react-router';
import userEvent from '@testing-library/user-event';
import { ApiError } from '@/api/client';
import { useAuthStore } from '@/stores/auth-store';

vi.mock('sonner', () => ({
  toast: { info: vi.fn(), success: vi.fn(), error: vi.fn(), warning: vi.fn() },
}));

vi.mock('@/api/auth', () => ({
  changePassword: vi.fn(),
}));

const auth = vi.hoisted(() => ({
  user: null as null | { username: string; must_change_password: boolean },
  login: vi.fn(),
  logout: vi.fn(),
  profileFailed: false,
  retryProfile: vi.fn(),
}));
vi.mock('@/hooks/use-auth', () => ({ useAuth: () => auth }));

import { changePassword } from '@/api/auth';
import { toast } from 'sonner';
import { ChangePasswordPage } from '../ChangePasswordPage';

const mockedChange = vi.mocked(changePassword);

function renderAt(from = '/maps') {
  function Wrapper({ children: _children }: { children: React.ReactNode }) {
    return (
      <MemoryRouter initialEntries={[{ pathname: '/change-password', state: { from } }]}>
        <Routes>
          <Route path="/change-password" element={<ChangePasswordPage />} />
          <Route path="/maps" element={<div>MAPS PAGE</div>} />
          <Route path="/login" element={<div>LOGIN PAGE</div>} />
        </Routes>
      </MemoryRouter>
    );
  }
  return render(<ChangePasswordPage />, { wrapper: Wrapper });
}

async function fill(current: string, next: string, confirm = next) {
  await userEvent.type(await screen.findByLabelText('Current password'), current);
  await userEvent.type(screen.getByLabelText('New password'), next);
  await userEvent.type(screen.getByLabelText('Confirm new password'), confirm);
  await userEvent.click(screen.getByRole('button', { name: 'Change password' }));
}

describe('ChangePasswordPage', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    auth.user = { username: 'admin', must_change_password: true };
    auth.profileFailed = false;
    useAuthStore.setState({ token: 'token' });
  });
  afterEach(() => useAuthStore.setState({ token: null }));

  it('changes the password, then signs back in with the new one', async () => {
    mockedChange.mockResolvedValue(undefined);
    auth.login.mockResolvedValue('current');
    renderAt();

    expect(await screen.findByRole('heading', { level: 1, name: 'Choose a new password' })).toBeInTheDocument();
    await fill('generated-secret', 'My-New-Password-1');

    await waitFor(() => expect(auth.login).toHaveBeenCalledWith('admin', 'My-New-Password-1', expect.any(Number)));
    expect(mockedChange).toHaveBeenCalledWith('generated-secret', 'My-New-Password-1');
  });

  it('refuses mismatched new passwords without calling the server', async () => {
    renderAt();

    await fill('generated-secret', 'My-New-Password-1', 'My-New-Password-2');

    expect(await screen.findByRole('alert')).toHaveTextContent("The new passwords don't match.");
    expect(mockedChange).not.toHaveBeenCalled();
    expect(screen.getByLabelText('Confirm new password')).toHaveFocus();
  });

  it('shows the server refusal and stays on the page', async () => {
    mockedChange.mockRejectedValue(new ApiError('The current password is incorrect.', 400));
    renderAt();

    await fill('wrong', 'My-New-Password-1');

    expect(await screen.findByRole('alert')).toHaveTextContent('The current password is incorrect.');
    expect(auth.login).not.toHaveBeenCalled();
    expect(screen.getByLabelText('Current password')).toHaveAttribute('aria-invalid', 'true');
  });

  it('sends a user who has nothing to change on to where they were going', async () => {
    auth.user = { username: 'admin', must_change_password: false };
    renderAt('/maps');

    expect(await screen.findByText('MAPS PAGE')).toBeInTheDocument();
  });

  it('leaves a session another tab started during the change alone', async () => {
    mockedChange.mockImplementation(async () => {
      useAuthStore.setState((state) => ({ token: 'other-tab', sessionEpoch: state.sessionEpoch + 1 }));
    });
    renderAt();

    await fill('generated-secret', 'My-New-Password-1');

    await waitFor(() => expect(toast.success).toHaveBeenCalledWith('Password changed. Sign in with your new password.'));
    expect(auth.login).not.toHaveBeenCalled();
    expect(useAuthStore.getState().token).toBe('other-tab');
  });

  it('asks for a new sign-in when another tab overtook the automatic one', async () => {
    mockedChange.mockResolvedValue(undefined);
    auth.login.mockResolvedValue('superseded');
    renderAt();

    await fill('generated-secret', 'My-New-Password-1');

    await waitFor(() => expect(toast.success).toHaveBeenCalledWith('Password changed. Sign in with your new password.'));
    expect(toast.success).not.toHaveBeenCalledWith('Password changed.');
  });

  it('keeps a session another tab started while the automatic sign-in failed', async () => {
    mockedChange.mockResolvedValue(undefined);
    auth.login.mockImplementation(async () => {
      useAuthStore.setState((state) => ({ token: 'other-tab', sessionEpoch: state.sessionEpoch + 1 }));
      throw new ApiError('offline', 503);
    });
    renderAt();

    await fill('generated-secret', 'My-New-Password-1');

    await waitFor(() => expect(toast.success).toHaveBeenCalledWith('Password changed. Sign in with your new password.'));
    expect(useAuthStore.getState().token).toBe('other-tab');
  });

  it('offers a retry and sign-out when the profile fails to load', async () => {
    auth.user = null;
    auth.profileFailed = true;
    renderAt();

    expect(await screen.findByRole('alert')).toHaveTextContent("Your account details couldn't be loaded.");
    await userEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(auth.retryProfile).toHaveBeenCalledTimes(1);
    await userEvent.click(screen.getByRole('button', { name: 'Sign out' }));
    expect(auth.logout).toHaveBeenCalledTimes(1);
    expect(useAuthStore.getState().token).toBe('token');
  });

  it('sends a signed-out visitor to sign in', async () => {
    useAuthStore.setState({ token: null });
    renderAt();

    expect(await screen.findByText('LOGIN PAGE')).toBeInTheDocument();
  });
});
