import { useState, useEffect, useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import { Loader2 } from 'lucide-react';
import { Checkbox } from '@/components/ui/checkbox';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table';
import { Label } from '@/components/ui/label';
import type { SettingItem } from '@/api/settings';

interface TabProps {
  settings: SettingItem[];
  envOnly: boolean;
  onSave: (changes: Record<string, unknown>) => void;
  onReset: (key: string) => void;
  isSaving: boolean;
  onDirtyChange?: (dirty: boolean) => void;
}

const CAPABILITY_KEYS = [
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

const ROLES = ['viewer', 'editor', 'admin'] as const;

type RolePermissions = Record<string, Record<string, boolean>>;

/** Admin column: these capabilities are always checked and disabled */
const ADMIN_LOCKED = new Set(['manage_users', 'manage_settings']);

/** The settings API refuses a save that gives one of these to another role. */
const ADMIN_ONLY = ['manage_users', 'manage_settings', 'transfer_workspace'];

function normalizePermissions(value: unknown): RolePermissions {
  const stored = (value ?? {}) as RolePermissions;
  const matrix: RolePermissions = {
    ...stored,
    admin: { ...stored.admin, transfer_workspace: stored.admin?.transfer_workspace ?? true },
  };
  // The settings API rejects legacy non-admin grants even when editing another permission.
  for (const [role, capabilities] of Object.entries(stored)) {
    const granted = role === 'admin' ? [] : ADMIN_ONLY.filter((key) => capabilities?.[key]);
    if (granted.length > 0) {
      matrix[role] = { ...capabilities, ...Object.fromEntries(granted.map((key) => [key, false])) };
    }
  }
  return matrix;
}

export function SettingsPermissionsTab({ settings, envOnly, onSave, onReset, isSaving, onDirtyChange }: TabProps) {
  const { t } = useTranslation('admin');
  const value = settings.find((s) => s.key === 'role_permissions')?.value;
  const savedMatrix = useMemo(() => normalizePermissions(value), [value]);
  const [draft, setDraft] = useState<{ source: RolePermissions; matrix: RolePermissions }>();
  const matrix = draft?.source === savedMatrix ? draft.matrix : savedMatrix;

  function handleToggle(role: string, capability: string, checked: boolean) {
    setDraft((prev) => {
      const current = prev?.source === savedMatrix ? prev.matrix : savedMatrix;
      return {
        source: savedMatrix,
        matrix: {
          ...current,
          [role]: {
            ...current[role],
            [capability]: checked,
          },
        },
      };
    });
  }

  const isDirty = useMemo(
    () => matrix !== savedMatrix && JSON.stringify(matrix) !== JSON.stringify(savedMatrix),
    [matrix, savedMatrix],
  );

  useEffect(() => {
    onDirtyChange?.(isDirty);
  }, [isDirty, onDirtyChange]);

  function handleSave() {
    onSave({ role_permissions: matrix });
  }

  function isLocked(role: string, capability: string): boolean {
    return role === 'admin' && ADMIN_LOCKED.has(capability);
  }

  return (
    <Card className="min-w-0">
      <CardHeader>
        <CardTitle level={2}>{t('settings.permissions.title')}</CardTitle>
        <CardDescription>
          {t('settings.permissions.description')}
        </CardDescription>
      </CardHeader>
      <CardContent className="min-w-0">
        <div className="@container min-w-0 max-w-full">
          <Table className="@max-2xl:block" aria-label={t('settings.permissions.title')}>
            <TableHeader className="@max-2xl:sr-only">
              <TableRow>
                <TableHead>{t('settings.permissions.capabilityHeader')}</TableHead>
                {ROLES.map((role) => (
                  <TableHead key={role} className="text-center">
                    {t(`roles.${role}`)}
                  </TableHead>
                ))}
              </TableRow>
            </TableHeader>
            <TableBody className="@max-2xl:block">
              {CAPABILITY_KEYS.map((key) => {
                const label = t(`settings.permissions.capabilities.${key}`);
                return (
                  <TableRow key={key} className="@max-2xl:grid @max-2xl:grid-cols-3">
                    <TableCell className="@max-2xl:col-span-full @max-2xl:px-1 @max-2xl:pb-1 @max-2xl:whitespace-normal @max-2xl:wrap-anywhere">
                      <Label className="font-normal">{label}</Label>
                      {key === 'export' && (
                        <p id="permission-export-description" className="max-w-prose whitespace-normal text-xs text-muted-foreground">
                          {t('settings.permissions.capabilities.exportDescription')}
                        </p>
                      )}
                    </TableCell>
                    {ROLES.map((role) => {
                      const id = `permission-${key}-${role}`;
                      const locked = isLocked(role, key);
                      const unavailable = role !== 'admin' && ADMIN_ONLY.includes(key);
                      const checked = locked ? true : (matrix[role]?.[key] ?? false);
                      return (
                        <TableCell key={role} className="text-center @max-2xl:px-0 @max-2xl:pt-0 @max-2xl:whitespace-normal">
                          <Label
                            htmlFor={id}
                            className="hidden @max-2xl:flex min-h-8 justify-center text-xs wrap-anywhere"
                          >
                            {t(`roles.${role}`)}
                          </Label>
                          <Checkbox
                            id={id}
                            checked={checked}
                            onCheckedChange={(v) => handleToggle(role, key, v === true)}
                            disabled={locked || unavailable || envOnly}
                            aria-label={t('settings.permissions.capabilityForRole', { capability: label, role: t(`roles.${role}`) })}
                            aria-describedby={key === 'export' ? 'permission-export-description' : undefined}
                          />
                        </TableCell>
                      );
                    })}
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        </div>

        <div className="flex flex-col items-stretch gap-3 pt-4 sm:flex-row sm:flex-wrap sm:items-center">
          <Button onClick={handleSave} disabled={!isDirty || envOnly || isSaving}>
            {isSaving ? <Loader2 className="me-2 h-4 w-4 animate-spin" /> : null}
            {t('common:save')}
          </Button>
          <Button variant="outline" onClick={() => onReset('role_permissions')} disabled={envOnly || isSaving}>
            {t('settings.actions.resetDefaults')}
          </Button>
          <Button variant="outline" onClick={() => setDraft(undefined)} disabled={!isDirty || isSaving}>
            {t('settings.actions.discard')}
          </Button>
        </div>
      </CardContent>
    </Card>
  );
}
