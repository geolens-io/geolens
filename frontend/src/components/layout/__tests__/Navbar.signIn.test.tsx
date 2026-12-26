import { useLocation } from 'react-router';
import userEvent from '@testing-library/user-event';
import { render, screen, within } from '@/test/test-utils';
import { Navbar } from '../Navbar';

vi.mock('@/hooks/use-auth', () => ({ useAuth: () => ({ user: null, logout: vi.fn() }) }));
vi.mock('@/hooks/use-permissions', () => ({ usePermissions: () => ({ can: () => false }) }));
vi.mock('@/hooks/use-settings-admin', () => ({ useSettingsAdmin: () => false }));
vi.mock('@/hooks/use-settings', () => ({ useFeatureFlags: () => ({ data: {} }) }));
vi.mock('@/components/create/CreateDatasetDialog', () => ({ CreateDatasetDialog: () => null }));
vi.mock('@/components/collections/CollectionCreateDialog', () => ({ CollectionCreateDialog: () => null }));
vi.mock('@/components/maps/MapCreateDialog', () => ({ MapCreateDialog: () => null }));
vi.mock('@/components/import/VrtCreateDialog', () => ({ VrtCreateDialog: () => null }));

function Destination() {
  const location = useLocation();
  return <p>{`${location.pathname} from ${(location.state as { from?: string } | null)?.from}`}</p>;
}

it.each(['header', 'menu'])('remembers the page when signing in from the %s', async (place) => {
  window.history.replaceState({}, '', '/datasets/abc?q=roads');
  const user = userEvent.setup();
  render(<><Navbar /><Destination /></>);

  if (place === 'menu') {
    await user.click(screen.getByRole('button', { name: 'Menu' }));
    await user.click(within(screen.getByRole('dialog')).getByRole('link', { name: 'Sign In' }));
  } else {
    await user.click(screen.getByRole('link', { name: 'Sign In' }));
  }

  expect(screen.getByText('/login from /datasets/abc?q=roads')).toBeInTheDocument();
});
