import { test, expect } from './helpers/session';

const TENANT_ADMIN_CAPABILITIES = [
  'upload',
  'create_layers',
  'export',
  'edit_metadata',
  'manage_collections',
  'use_ai_chat',
  'manage_users',
  'manage_settings',
  'transfer_workspace',
] as const;

const ALL_CAPABILITIES = [
  ...TENANT_ADMIN_CAPABILITIES,
  'manage_tenants',
] as const;

test.describe('Permissions', () => {
  test('settings: permissions tab loads with matrix', async ({ page }) => {
    await page.goto('/admin/settings/permissions');

    // Verify permissions page heading
    await expect(
      page.getByRole('heading', { level: 1, name: 'Permissions' }),
    ).toBeVisible();

    // Verify matrix card
    await expect(page.getByText('Role Permissions')).toBeVisible({
      timeout: 10_000,
    });

    await expect(page.getByText('Upload Datasets', { exact: true })).toBeVisible();
    await expect(page.getByText('Create Layers', { exact: true })).toBeVisible();
    await expect(page.getByText('Export Data', { exact: true })).toBeVisible();
    await expect(page.getByText('Edit Metadata', { exact: true })).toBeVisible();
    await expect(page.getByText('Manage Collections', { exact: true })).toBeVisible();
    await expect(page.getByText('AI Chat', { exact: true })).toBeVisible();
    await expect(page.getByText('Manage Users', { exact: true })).toBeVisible();
    await expect(page.getByText('Manage Settings', { exact: true })).toBeVisible();
    await expect(page.getByText('Export workspace', { exact: true })).toBeVisible();
    const exportAdmin = page.getByRole('checkbox', { name: 'Export workspace for Admin', exact: true });
    await expect(exportAdmin).toBeChecked();
    await expect(exportAdmin).toBeEnabled();
    for (const role of ['Viewer', 'Editor']) {
      const checkbox = page.getByRole('checkbox', { name: `Export workspace for ${role}`, exact: true });
      await expect(checkbox).not.toBeChecked();
      await expect(checkbox).toBeDisabled();
    }

    // Verify role column headers
    await expect(page.getByRole('columnheader', { name: 'viewer' })).toBeVisible();
    await expect(page.getByRole('columnheader', { name: 'editor' })).toBeVisible();
    await expect(page.getByRole('columnheader', { name: 'admin' })).toBeVisible();

    // Verify Save and Reset buttons
    await expect(page.getByRole('button', { name: 'Save' })).toBeVisible();
    await expect(
      page.getByRole('button', { name: 'Reset to Defaults' }),
    ).toBeVisible();
  });

  test('admin lockout: manage_users and manage_settings checkboxes are disabled for admin', async ({
    page,
  }) => {
    await page.goto('/admin/settings/permissions');

    await expect(page.getByText('Role Permissions')).toBeVisible({
      timeout: 10_000,
    });

    // Admin manage_users checkbox should be checked and disabled
    const manageUsersAdmin = page.getByRole('checkbox', {
      name: 'Manage Users for Admin',
    });
    await expect(manageUsersAdmin).toBeChecked();
    await expect(manageUsersAdmin).toBeDisabled();

    // Admin manage_settings checkbox should be checked and disabled
    const manageSettingsAdmin = page.getByRole('checkbox', {
      name: 'Manage Settings for Admin',
    });
    await expect(manageSettingsAdmin).toBeChecked();
    await expect(manageSettingsAdmin).toBeDisabled();
  });

  test('permissions API: /auth/me/permissions returns capabilities', async ({
    request,
  }) => {
    // Login to get token
    const loginResp = await request.post('/api/auth/login', {
      form: {
        username: process.env.GEOLENS_ADMIN_USERNAME ?? 'admin',
        password: process.env.GEOLENS_ADMIN_PASSWORD ?? 'admin',
      },
    });
    expect(loginResp.ok()).toBeTruthy();
    const { access_token } = await loginResp.json();

    // Fetch permissions
    const permResp = await request.get('/api/auth/me/permissions/', {
      headers: { Authorization: `Bearer ${access_token}` },
    });
    expect(permResp.ok()).toBeTruthy();
    const data = await permResp.json();

    // Admin should have all tenant-scoped capabilities set to true. The
    // fleet-level manage_tenants key is present but deployment-specific.
    expect(data.permissions).toBeDefined();
    const perms = data.permissions;
    expect(Object.keys(perms).sort()).toEqual([...ALL_CAPABILITIES].sort());
    for (const key of TENANT_ADMIN_CAPABILITIES) {
      expect(perms[key]).toBe(true);
    }
    expect(typeof perms.manage_tenants).toBe('boolean');
  });

  test('navbar: admin sees Maps, Admin in the user menu, and Import in the Create menu', async ({
    page,
  }) => {
    await page.goto('/');
    await expect(
      page.getByRole('combobox', { name: 'Search the catalog...' }),
    ).toBeVisible();

    // Admin should see all permission-gated nav links
    const nav = page.locator('header nav');
    await expect(nav.getByRole('link', { name: 'Maps' })).toBeVisible();

    await page.getByRole('button', { name: /user menu/i }).click();
    await expect(page.getByRole('menuitem', { name: 'Admin' })).toBeVisible();
    await page.keyboard.press('Escape');

    await page.getByRole('button', { name: 'Create' }).click();
    await expect(page.getByRole('menuitem', { name: 'Import Data' })).toBeVisible();
  });
});
