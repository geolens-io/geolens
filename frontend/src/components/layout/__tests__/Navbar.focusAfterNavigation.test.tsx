import { render, screen } from '@/test/test-utils';
import userEvent from '@testing-library/user-event';
import { Navbar } from '../Navbar';

vi.mock('@/hooks/use-auth', () => ({
  useAuth: () => ({ user: { username: 'Catalog reader' }, logout: vi.fn() }),
}));
vi.mock('@/hooks/use-permissions', () => ({
  usePermissions: () => ({ can: () => false }),
}));
vi.mock('@/hooks/use-settings-admin', () => ({ useSettingsAdmin: () => false }));
vi.mock('@/hooks/use-settings', () => ({
  useFeatureFlags: () => ({ data: { enable_dataset_editing: false } }),
}));

function renderNavbar() {
  return render(
    <>
      <Navbar />
      <main id="main-content" tabIndex={-1} />
    </>,
  );
}

const main = () => document.getElementById('main-content');

describe('Navbar menus after navigation', () => {
  it('moves focus to the page when a mobile menu link navigates', async () => {
    const user = userEvent.setup();
    renderNavbar();
    await user.click(screen.getByRole('button', { name: 'Menu' }));
    await user.click(await screen.findByRole('link', { name: 'Maps' }));
    await vi.waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(document.activeElement).toBe(main());
  });

  it('returns focus to the menu button when the mobile menu closes without navigating', async () => {
    const user = userEvent.setup();
    renderNavbar();
    const trigger = screen.getByRole('button', { name: 'Menu' });
    await user.click(trigger);
    await screen.findByRole('dialog');
    await user.keyboard('{Escape}');
    await vi.waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(document.activeElement).toBe(trigger);
  });

  it('moves focus to the page when a user menu link navigates', async () => {
    const user = userEvent.setup();
    renderNavbar();
    await user.click(screen.getByRole('button', { name: /catalog reader|account|user/i }));
    await user.click(await screen.findByRole('menuitem', { name: /settings/i }));
    await vi.waitFor(() => expect(screen.queryByRole('menu')).not.toBeInTheDocument());
    expect(document.activeElement).toBe(main());
  });

  it('returns focus to the user menu button when it closes without navigating', async () => {
    const user = userEvent.setup();
    renderNavbar();
    const trigger = screen.getByRole('button', { name: /catalog reader|account|user/i });
    await user.click(trigger);
    await screen.findByRole('menu');
    await user.keyboard('{Escape}');
    await vi.waitFor(() => expect(screen.queryByRole('menu')).not.toBeInTheDocument());
    expect(document.activeElement).toBe(trigger);
  });
});
