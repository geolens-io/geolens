import type { ComponentProps } from 'react';
import userEvent from '@testing-library/user-event';
import { render, screen } from '@/test/test-utils';
import type { SettingItem } from '@/api/settings';
import { SettingsPermissionsTab } from '../SettingsPermissionsTab';

function permissionSettings(value: SettingItem['value']): SettingItem[] {
  return [{ key: 'role_permissions', label: 'Role permissions', source: 'overridden', value }];
}

function renderTab(props: Partial<ComponentProps<typeof SettingsPermissionsTab>> = {}) {
  const tabProps = {
    settings: [],
    envOnly: false,
    onSave: vi.fn(),
    onReset: vi.fn(),
    isSaving: false,
    onDirtyChange: vi.fn(),
    ...props,
  };
  return { ...tabProps, ...render(<SettingsPermissionsTab {...tabProps} />) };
}

function exportPermission(role: string) {
  return screen.getByRole('checkbox', { name: `Export workspace for ${role}` });
}

describe('workspace export permission', () => {
  it.each([
    { input: 'no settings', settings: [] },
    { input: 'legacy settings', settings: permissionSettings({ admin: { manage_users: true, manage_settings: true } }) },
  ])(
    'shows the administrator default with $input without making the matrix dirty',
    ({ settings }) => {
      const { onDirtyChange } = renderTab({ settings });
      expect(exportPermission('Admin')).toBeChecked();
      expect(exportPermission('Admin')).toBeEnabled();
      for (const role of ['Editor', 'Viewer']) {
        expect(exportPermission(role)).not.toBeChecked();
        expect(exportPermission(role)).toBeDisabled();
      }
      expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled();
      expect(onDirtyChange).toHaveBeenCalledExactlyOnceWith(false);
    },
  );

  it('saves a revocation and clears stale grants while preserving other permissions', async () => {
    const user = userEvent.setup();
    const settings = permissionSettings({
      admin: { manage_users: true, manage_settings: true, future_capability: false },
      editor: { transfer_workspace: true, upload: true },
      viewer: { transfer_workspace: true },
      contributor: { transfer_workspace: true, future_capability: true },
    });
    const { onDirtyChange, onSave } = renderTab({ settings });
    const admin = exportPermission('Admin');
    for (const role of ['Editor', 'Viewer']) {
      expect(exportPermission(role)).not.toBeChecked();
      expect(exportPermission(role)).toBeDisabled();
    }
    const save = screen.getByRole('button', { name: 'Save' });
    expect(save).toBeDisabled();
    expect(onDirtyChange).toHaveBeenCalledExactlyOnceWith(false);

    await user.click(admin);
    expect(admin).not.toBeChecked();
    expect(onDirtyChange).toHaveBeenLastCalledWith(true);
    await user.click(admin);
    expect(save).toBeDisabled();
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);

    await user.click(admin);
    await user.click(save);
    expect(onSave).toHaveBeenCalledExactlyOnceWith({
      role_permissions: {
        admin: { manage_users: true, manage_settings: true, future_capability: false, transfer_workspace: false },
        editor: { transfer_workspace: false, upload: true },
        viewer: { transfer_workspace: false },
        contributor: { transfer_workspace: false, future_capability: true },
      },
    });
  });

  it('honors a saved revocation and restores it when edits are discarded', async () => {
    const user = userEvent.setup();
    const { onDirtyChange } = renderTab({
      settings: permissionSettings({ admin: { manage_users: true, manage_settings: true, transfer_workspace: false } }),
    });
    const admin = exportPermission('Admin');
    expect(admin).not.toBeChecked();
    expect(onDirtyChange).toHaveBeenCalledExactlyOnceWith(false);
    await user.click(admin);
    expect(admin).toBeChecked();
    await user.click(screen.getByRole('button', { name: 'Discard Changes' }));
    expect(admin).not.toBeChecked();
    expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled();
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);
  });

  it.each(['Manage Users', 'Manage Settings', 'Export workspace'])('offers %s to administrators only', (capability) => {
    renderTab({ settings: permissionSettings({ admin: { manage_users: true, manage_settings: true }, editor: {}, viewer: {} }) });

    for (const role of ['Viewer', 'Editor']) {
      const box = screen.getByRole('checkbox', { name: `${capability} for ${role}` });
      expect(box).toBeDisabled();
      expect(box).not.toBeChecked();
    }
  });

  it('leaves out a stored grant the server refuses, so another change can be saved', async () => {
    const user = userEvent.setup();
    const onSave = vi.fn();
    renderTab({
      onSave,
      settings: permissionSettings({
        admin: { manage_users: true, manage_settings: true },
        editor: { manage_users: true, upload: true },
      }),
    });

    await user.click(screen.getByRole('checkbox', { name: 'Upload Datasets for Editor' }));
    await user.click(screen.getByRole('button', { name: 'Save' }));

    expect(onSave.mock.calls[0][0].role_permissions.editor).toEqual({ manage_users: false, upload: false });
  });
});
