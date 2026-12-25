import { changeTestLanguage } from '@/test/i18n';
import { render, screen, within } from '@/test/test-utils';
import userEvent from '@testing-library/user-event';
import { useLocation } from 'react-router';
import { UserList } from '../UserList';

const { mockUseUserList } = vi.hoisted(() => ({ mockUseUserList: vi.fn() }));

vi.mock('@/hooks/use-admin', () => ({
  useUserList: (...args: unknown[]) => mockUseUserList(...args),
  useApproveUser: () => ({ mutateAsync: vi.fn(), error: null, isPending: false }),
  useRejectUser: () => ({ mutateAsync: vi.fn(), error: null, isPending: false }),
  useDeactivateUser: () => ({ mutateAsync: vi.fn(), error: null, isPending: false }),
}));

// Radix Select needs pointer-capture APIs jsdom does not implement; the
// sibling CardHeaderPatterns suite swaps in a native select for the same
// reason. The filter's own behaviour is covered there, not here.
vi.mock('../FilterSelect', () => ({
  FilterSelect: ({
    ariaLabel,
    value,
    onChange,
    options,
  }: {
    ariaLabel?: string;
    value: string;
    onChange: (value: string) => void;
    options: { value: string; label: string }[];
  }) => (
    <select
      aria-label={ariaLabel}
      value={value}
      onChange={(event) => onChange(event.target.value)}
    >
      {options.map((option) => (
        <option key={option.value} value={option.value}>
          {option.label}
        </option>
      ))}
    </select>
  ),
}));

vi.mock('../UserCreateDialog', () => ({ UserCreateDialog: () => null }));
vi.mock('../UserEditDialog', () => ({ UserEditDialog: () => null }));
vi.mock('../UserDeleteDialog', () => ({ UserDeleteDialog: () => null }));

/** Surfaces the live URL so state->URL can be asserted, not just URL->state. */
function LocationProbe() {
  const location = useLocation();
  return <output data-testid="location">{location.search}</output>;
}

function lastCall() {
  return mockUseUserList.mock.calls.at(-1)?.[0] as Record<string, unknown>;
}

function renderList(route = '/admin/users') {
  return render(
    <>
      <UserList />
      <LocationProbe />
    </>,
    { route },
  );
}

beforeEach(() => {
  mockUseUserList.mockReset();
  mockUseUserList.mockReturnValue({
    data: { users: [], total: 0 },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  });
});

describe('UserList sorting', () => {
  it('requests the historical created_at ascending order by default', () => {
    renderList();

    expect(lastCall()).toMatchObject({ sort: 'created_at', order: 'asc' });
  });

  it('names the sortable header with its visible label plus the next action', () => {
    renderList();

    // The accessible name must CONTAIN the visible label (WCAG 2.5.3) — an
    // aria-label would have replaced it.
    expect(
      screen.getByRole('button', { name: 'Username, sort ascending' }),
    ).toBeInTheDocument();
  });

  it('marks sort state with aria-sort on the th, not on the button', () => {
    renderList('/admin/users?sort=username&order=desc');

    expect(screen.getByRole('columnheader', { name: /Username/ })).toHaveAttribute(
      'aria-sort',
      'descending',
    );
    expect(screen.getByRole('columnheader', { name: /Email/ })).toHaveAttribute(
      'aria-sort',
      'none',
    );
    // The active header now offers the opposite direction.
    expect(
      screen.getByRole('button', { name: 'Username, sort ascending' }),
    ).toBeInTheDocument();
  });

  it('sorts ascending on first activation and flips on the second', async () => {
    const user = userEvent.setup();
    renderList();

    await user.click(screen.getByRole('button', { name: /^Username/ }));
    expect(lastCall()).toMatchObject({ sort: 'username', order: 'asc' });

    await user.click(screen.getByRole('button', { name: /^Username/ }));
    expect(lastCall()).toMatchObject({ sort: 'username', order: 'desc' });
  });

  it('flips the default column to descending on first activation', async () => {
    const user = userEvent.setup();
    renderList();

    // Created is already the active ascending sort, so activating it must
    // reverse rather than re-assert ascending.
    await user.click(screen.getByRole('button', { name: /^Created/ }));

    expect(lastCall()).toMatchObject({ sort: 'created_at', order: 'desc' });
  });

  it('is operable from the keyboard', async () => {
    const user = userEvent.setup();
    renderList();

    const header = screen.getByRole('button', { name: /^Email/ });
    header.focus();
    await user.keyboard('{Enter}');

    expect(lastCall()).toMatchObject({ sort: 'email', order: 'asc' });
  });

  it('owns sort state in the URL', async () => {
    const user = userEvent.setup();
    renderList();

    await user.click(screen.getByRole('button', { name: /^Status/ }));

    const search = screen.getByTestId('location').textContent ?? '';
    expect(new URLSearchParams(search).get('sort')).toBe('status');
    expect(new URLSearchParams(search).get('order')).toBe('asc');
  });

  it('reads sort state back out of the URL', () => {
    renderList('/admin/users?sort=last_login_at&order=desc');

    expect(lastCall()).toMatchObject({ sort: 'last_login_at', order: 'desc' });
  });

  it('reads role membership from the URL and sends it with the list request', () => {
    renderList('/admin/users?role=editor');

    expect(screen.getByRole('combobox', { name: 'Role' })).toHaveValue('editor');
    expect(lastCall()).toMatchObject({ role: 'editor' });
  });

  it('writes role changes to the URL while preserving sort state', async () => {
    const user = userEvent.setup();
    renderList('/admin/users?sort=username&order=desc');

    await user.selectOptions(screen.getByRole('combobox', { name: 'Role' }), 'admin');

    const params = new URLSearchParams(screen.getByTestId('location').textContent ?? '');
    expect(params.get('role')).toBe('admin');
    expect(params.get('sort')).toBe('username');
    expect(params.get('order')).toBe('desc');
    expect(lastCall()).toMatchObject({ role: 'admin', sort: 'username', order: 'desc' });
  });

  it('ignores unknown role values instead of sending them to the API', () => {
    renderList('/admin/users?role=owner');

    expect(screen.getByRole('combobox', { name: 'Role' })).toHaveValue('');
    expect(lastCall().role).toBeUndefined();
  });

  it('falls back to the default for a sort field the API would refuse', () => {
    renderList('/admin/users?sort=password_hash&order=sideways');

    expect(lastCall()).toMatchObject({ sort: 'created_at', order: 'asc' });
  });

  it('returns to the first page when the ordering changes', async () => {
    const user = userEvent.setup();
    mockUseUserList.mockReturnValue({
      data: { users: [], total: 100 },
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    });
    renderList();

    await user.click(screen.getByRole('button', { name: 'Next' }));
    expect(lastCall()).toMatchObject({ skip: 20 });

    await user.click(screen.getByRole('button', { name: /^Username/ }));
    // Page 3 of the old ordering names different rows under the new one.
    expect(lastCall()).toMatchObject({ skip: 0, sort: 'username' });
  });

  it('returns to the first page when the role filter changes', async () => {
    const user = userEvent.setup();
    mockUseUserList.mockReturnValue({
      data: { users: [], total: 100 },
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    });
    renderList();

    await user.click(screen.getByRole('button', { name: 'Next' }));
    expect(lastCall()).toMatchObject({ skip: 20 });
    await user.selectOptions(screen.getByRole('combobox', { name: 'Role' }), 'viewer');

    expect(lastCall()).toMatchObject({ skip: 0, role: 'viewer' });
  });

  it('composes sort with the status filter instead of replacing it', async () => {
    const user = userEvent.setup();
    renderList();

    await user.selectOptions(screen.getByRole('combobox', { name: 'Status' }), 'pending');
    await user.click(screen.getByRole('button', { name: /^Username/ }));

    expect(lastCall()).toMatchObject({
      status: 'pending',
      sort: 'username',
      order: 'asc',
    });
  });

  it('offers no sort control for columns the API cannot order', () => {
    renderList();

    for (const label of ['Roles', 'File storage', 'Actions']) {
      const header = screen.getByRole('columnheader', { name: label });
      expect(within(header).queryByRole('button')).toBeNull();
      expect(header).not.toHaveAttribute('aria-sort');
    }
  });
});

describe('UserList pinned actions', () => {
  it('pins the Actions column header at the end edge', () => {
    renderList();

    expect(screen.getByRole('columnheader', { name: 'Actions' })).toHaveClass('sticky', 'end-0', 'bg-card');
    // The list is empty here, so only the pinned header cell can trigger the padding.
    expect(screen.getByRole('region', { name: 'Users' })).toHaveClass('has-[.sticky.end-0]:scroll-pe-32');
  });
});

it.each([
  ['en', 'Viewer', 'Editor', 'Unlimited'],
  ['de', 'Betrachter', 'Bearbeiter', 'Unbegrenzt'],
  ['es', 'Lector', 'Editor', 'Ilimitado'],
  ['fr', 'Lecteur', 'Éditeur', 'Illimité'],
  ['zh', '查看者', '编辑者', '无限制'],
] as const)('displays roles and quotas in %s', async (lng, viewer, editor, unlimited) => {
  await changeTestLanguage(lng);
  const base = { status: 'active', is_active: true, created_at: '2026-01-01' };
  mockUseUserList.mockReturnValue({
    data: {
      total: 2,
      users: [
        { ...base, id: '1', username: 'Alice', roles: ['viewer', 'custom.role'], quota_usage: { bytes_used: 0, storage_cap: 0 } },
        { ...base, id: '2', username: 'Bob', roles: ['editor'], quota_usage: { bytes_used: 32, storage_cap: 1024 } },
      ],
    },
  });
  renderList();
  const alice = within(screen.getByRole('row', { name: /Alice/ }));
  expect(alice.getByText(viewer)).toBeVisible();
  expect(alice.getByText('custom.role')).toBeVisible();
  expect(alice.getByText(`0 B / ${unlimited}`)).toBeVisible();
  const bob = within(screen.getByRole('row', { name: /Bob/ }));
  expect(bob.getByText(editor)).toBeVisible();
  expect(bob.getByText('32 B / 1 KB')).toBeVisible();
});

describe('UserList status on narrow screens', () => {
  beforeEach(() => changeTestLanguage('en'));
  beforeEach(() => {
    mockUseUserList.mockReturnValue({
      data: {
        users: [{
          id: 'user-1', username: 'sample', email: null, roles: ['viewer'], status: 'pending', is_active: false,
          quota_usage: null, last_login_at: null, created_at: '2026-01-01T00:00:00Z', can_reset_password: true,
        }],
        total: 1,
      },
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    });
  });

  it('sits under the username below xl in place of the Status column', () => {
    renderList();

    const compact = screen.getByTestId('user-status-compact');
    expect(compact).toHaveClass('xl:hidden');
    expect(compact).toHaveTextContent('Pending');
    expect(compact.closest('td')).toHaveTextContent('sample');
    expect(screen.getByRole('columnheader', { name: /^Status/ })).toHaveClass('max-xl:hidden');
  });

  it('keeps the Status column while the list is sorted by it', () => {
    renderList('/admin/users?sort=status&order=asc');

    expect(screen.getByRole('columnheader', { name: /^Status/ })).not.toHaveClass('max-xl:hidden');
    expect(screen.queryByTestId('user-status-compact')).not.toBeInTheDocument();
  });
});
