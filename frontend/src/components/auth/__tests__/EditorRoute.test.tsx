/** The import route follows the capabilities the server reports, not the role name. */
import { MemoryRouter, Routes, Route } from 'react-router';
import userEvent from '@testing-library/user-event';
import { render, screen } from '@testing-library/react';
import { EditorRoute } from '../EditorRoute';

const hoisted = vi.hoisted(() => ({
  permissions: null as Record<string, boolean> | null,
  isError: false,
  refetch: vi.fn(),
}));
vi.mock('@/hooks/use-permissions', () => ({
  usePermissions: () => ({
    permissions: hoisted.permissions,
    can: (capability: string) => hoisted.permissions?.[capability] === true,
    isError: hoisted.isError,
    refetch: hoisted.refetch,
  }),
}));

function renderRoute() {
  return render(
    <MemoryRouter initialEntries={['/import']}>
      <Routes>
        <Route element={<EditorRoute />}>
          <Route path="import" element={<div>Import page</div>} />
        </Route>
      </Routes>
    </MemoryRouter>,
  );
}

describe('EditorRoute', () => {
  beforeEach(() => {
    hoisted.permissions = null;
    hoisted.isError = false;
    hoisted.refetch.mockClear();
  });

  it.each(['upload', 'create_layers'])('admits anyone whose role has %s', (capability) => {
    hoisted.permissions = { [capability]: true };
    renderRoute();

    expect(screen.getByText('Import page')).toBeInTheDocument();
  });

  it('says what is missing and offers a way out without a right to import', () => {
    hoisted.permissions = { upload: false, create_layers: false, edit_metadata: true };
    renderRoute();

    expect(screen.queryByText('Import page')).not.toBeInTheDocument();
    expect(screen.getByRole('heading', { level: 1, name: "You can't import data" })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Go to home' })).toHaveAttribute('href', '/');
  });

  it('refuses nobody while the permissions load', () => {
    renderRoute();

    expect(screen.queryByText('Import page')).not.toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: "You can't import data" })).not.toBeInTheDocument();
  });

  it('offers a retry when the permissions cannot be read', async () => {
    hoisted.isError = true;
    renderRoute();

    await userEvent.click(screen.getByRole('button', { name: /retry|try again/i }));
    expect(hoisted.refetch).toHaveBeenCalledOnce();
  });
});
