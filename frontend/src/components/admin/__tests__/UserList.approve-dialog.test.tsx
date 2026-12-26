// The Approve-user role combobox had a bare <label> with no
// htmlFor and RoleSelect was called without its id prop, so the combobox
// that decides a pending signup's role (viewer/editor/admin) announced as
// unnamed. Both sibling dialogs (UserCreateDialog, UserEditDialog) already
// pass id + <Label htmlFor>; this pins the same pattern here.
import { render, screen } from '@/test/test-utils';
import userEvent from '@testing-library/user-event';
import { UserList } from '../UserList';
import type { UserResponse } from '@/types/api';

const { mockUseUserList, approve } = vi.hoisted(() => ({ mockUseUserList: vi.fn(), approve: vi.fn() }));

vi.mock('@/hooks/use-admin', () => ({
  useUserList: (...args: unknown[]) => mockUseUserList(...args),
  useApproveUser: () => ({ mutateAsync: approve, error: null, isPending: false }),
  useRejectUser: () => ({ mutateAsync: vi.fn(), error: null, isPending: false }),
  useDeactivateUser: () => ({ mutateAsync: vi.fn(), error: null, isPending: false }),
}));

const settings = vi.hoisted(() => ({ admin: true, tabs: {} as Record<string, { key: string; value: unknown }[]> }));
vi.mock('@/hooks/use-settings-admin', () => ({ useSettingsAdmin: () => settings.admin }));
vi.mock('@/hooks/use-settings', async (original) => ({
  ...(await original<typeof import('@/hooks/use-settings')>()),
  useAllSettings: ({ enabled }: { enabled: boolean }) => ({ data: enabled ? settings : undefined }),
}));

vi.mock('../UserCreateDialog', () => ({ UserCreateDialog: () => null }));
vi.mock('../UserEditDialog', () => ({ UserEditDialog: () => null }));
vi.mock('../UserDeleteDialog', () => ({ UserDeleteDialog: () => null }));

const pendingUser: UserResponse = {
  id: 'u1',
  username: 'pending-alice',
  email: 'alice@example.com',
  is_active: false,
  status: 'pending',
  last_login_at: null,
  can_reset_password: true,
  must_change_password: false,
  created_at: '2026-08-01T00:00:00Z',
  roles: [],
};

beforeEach(() => {
  // jsdom has no scrollIntoView, which the open role list calls.
  Element.prototype.scrollIntoView = vi.fn();
  mockUseUserList.mockReset();
  mockUseUserList.mockReturnValue({
    data: { users: [pendingUser], total: 1 },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  });
});

describe('UserList approve dialog', () => {
  it('#1778 — the role combobox has an accessible name', async () => {
    const user = userEvent.setup();
    render(<UserList />);

    await user.click(screen.getByRole('button', { name: /pending-alice/i }));
    await user.click(await screen.findByRole('menuitem', { name: /approve/i }));

    expect(screen.getByRole('combobox', { name: /role/i })).toBeInTheDocument();
  });

  it.each([
    ['the role set for new sign-ups', { auth: [{ key: 'registration_default_role', value: 'editor' }] }, /editor/i],
    ['Viewer when the settings are not readable', null, /viewer/i],
  ])('preselects %s', async (_name, tabs, role) => {
    settings.admin = tabs !== null;
    settings.tabs = tabs ?? { auth: [{ key: 'registration_default_role', value: 'editor' }] };
    const user = userEvent.setup();
    render(<UserList />);

    await user.click(screen.getByRole('button', { name: /pending-alice/i }));
    await user.click(await screen.findByRole('menuitem', { name: /approve/i }));

    expect(screen.getByRole('combobox', { name: /role/i })).toHaveTextContent(role);
  });

  it.each([
    ['follows settings that load after the dialog opened', null, 'editor'],
    ['keeps a role chosen before the settings loaded', 'Admin', 'admin'],
    ['keeps the preselected role when it is picked before the settings loaded', 'Viewer', 'viewer'],
  ])('%s', async (_name, choice, sent) => {
    settings.admin = true;
    settings.tabs = {};
    approve.mockClear();
    const user = userEvent.setup();
    const { rerender } = render(<UserList />);
    await user.click(screen.getByRole('button', { name: /pending-alice/i }));
    await user.click(await screen.findByRole('menuitem', { name: /approve/i }));
    if (choice) {
      await user.click(screen.getByRole('combobox', { name: /role/i }));
      await user.click(await screen.findByRole('option', { name: choice }));
    }

    settings.tabs = { auth: [{ key: 'registration_default_role', value: 'editor' }] };
    rerender(<UserList />);
    await user.click(screen.getByRole('button', { name: 'Approve' }));
    expect(approve).toHaveBeenCalledExactlyOnceWith({ userId: 'u1', role: sent });
  });
});
