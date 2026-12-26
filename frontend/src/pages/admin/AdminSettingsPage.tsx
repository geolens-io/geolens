import { useState, useCallback } from 'react';
import { useTranslation } from 'react-i18next';
import { useParams, Navigate } from 'react-router';
import { PageHeader } from '@/components/layout/PageHeader';
import { Skeleton } from '@/components/ui/skeleton';
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog';
import { EnvOnlyBanner } from '@/components/admin/settings/EnvOnlyBanner';
import { ResetConfirmDialog } from '@/components/admin/settings/ResetConfirmDialog';
import { SettingsGeneralTab } from '@/components/admin/settings/SettingsGeneralTab';
import { SettingsAuthTab } from '@/components/admin/settings/SettingsAuthTab';
import { SettingsAITab } from '@/components/admin/settings/SettingsAITab';
import { SettingsNetworkTab } from '@/components/admin/settings/SettingsNetworkTab';
import { SettingsStorageTab } from '@/components/admin/settings/SettingsStorageTab';
import { SettingsMapTab } from '@/components/admin/settings/SettingsMapTab';
import { SettingsPermissionsTab } from '@/components/admin/settings/SettingsPermissionsTab';
import { SettingsAppearanceTab } from '@/components/admin/settings/SettingsAppearanceTab';
import { useAllSettings, useConfigMode, useUpdateSettings, useResetSettings } from '@/hooks/use-settings';
import { useUnsavedGuard } from '@/hooks/use-unsaved-guard';
import { useEdition } from '@/hooks/use-edition';
import type { SettingItem } from '@/api/settings';
import { SettingsResets, usePageResets, type ResetHandler } from '@/components/admin/settings/useSettingsForm';
import { useDocumentTitle } from '@/hooks/use-document-title';

// Exported for the App route-table guard: a static
// `admin/settings/<key>` route outranks `admin/settings/:tab`, so any static
// path matching one of these keys silently steals the tab from this page.
export const ALL_TAB_KEYS = ['general', 'auth', 'ai', 'network', 'storage', 'map', 'permissions', 'appearance'] as const;
type TabKey = typeof ALL_TAB_KEYS[number];

const TAB_LABELS: Record<TabKey, string> = {
  general: 'settings.tabs.general',
  auth: 'settings.tabs.auth',
  ai: 'settings.tabs.ai',
  network: 'settings.tabs.network',
  storage: 'settings.tabs.storage',
  map: 'settings.tabs.map',
  permissions: 'settings.tabs.permissions',
  appearance: 'settings.tabs.appearance',
};

// A reset is sent at once, with no Save step, so one that throws away what an
// administrator entered, breaks addresses in use or loosens a rule for everyone
// asks first. The Auth tab asks for sign-up and sign-in rules, the AI tab for the
// embedding model and dimensions.
const RESET_WARNINGS: Record<string, string> = {
  role_permissions: 'settings.resetConfirm.rolePermissions',
  basemaps: 'settings.resetConfirm.basemaps',
  cors_allowed_origins: 'settings.resetConfirm.corsOrigins',
  story_frame_hosts: 'settings.resetConfirm.storyFrameHosts',
  restrict_public_visibility: 'settings.resetConfirm.publicVisibility',
  upload_allowed_extensions: 'settings.resetConfirm.uploadExtensions',
  previous_versions_kept: 'settings.resetConfirm.previousVersions',
  ai_send_sample_values: 'settings.resetConfirm.sampleValues',
  public_app_url: 'settings.resetConfirm.publicUrl',
  public_api_url: 'settings.resetConfirm.publicUrl',
  llm_provider: 'settings.resetConfirm.aiDestination',
  openai_base_url: 'settings.resetConfirm.aiDestination',
  embedding_base_url: 'settings.resetConfirm.aiDestination',
  login_rate_limit: 'settings.resetConfirm.rateLimit',
  global_rate_limit: 'settings.resetConfirm.rateLimit',
  semantic_search_rate_limit: 'settings.resetConfirm.rateLimit',
  basemap_proxy_rate_limit: 'settings.resetConfirm.rateLimit',
  ai_enabled: 'settings.resetConfirm.loosens',
  require_metadata_for_publish: 'settings.resetConfirm.loosens',
  max_storage_bytes_per_user: 'settings.resetConfirm.loosens',
  max_datasets_per_user: 'settings.resetConfirm.loosens',
  max_story_image_mb_per_user: 'settings.resetConfirm.loosens',
  max_ai_tokens_per_user_per_day: 'settings.resetConfirm.loosens',
};

const TAB_COMPONENTS: Record<TabKey, React.ComponentType<{
  settings: SettingItem[];
  envOnly: boolean;
  onSave: (changes: Record<string, unknown>) => void | Promise<boolean>;
  onReset: ResetHandler;
  isSaving: boolean;
  settingsUpdatedAt?: number;
  saveFailed?: boolean;
  saveError?: unknown;
  onDirtyChange?: (dirty: boolean) => void;
  dismissedFieldKeys?: readonly string[];
  onDismissFieldErrors?: (keys: readonly string[]) => void;
}>> = {
  general: SettingsGeneralTab,
  auth: SettingsAuthTab,
  ai: SettingsAITab,
  network: SettingsNetworkTab,
  storage: SettingsStorageTab,
  map: SettingsMapTab,
  permissions: SettingsPermissionsTab,
  appearance: SettingsAppearanceTab,
};

export function AdminSettingsPage() {
  const { t } = useTranslation('admin');
  useDocumentTitle(t('common:pageTitle.adminSettings'));
  const { tab } = useParams<{ tab: string }>();
  const { data: allSettings, dataUpdatedAt, isLoading, isError, error, refetch } = useAllSettings();
  const { data: configMode } = useConfigMode();
  const updateMutation = useUpdateSettings();
  const resetMutation = useResetSettings();
  const resets = usePageResets(
    allSettings,
    dataUpdatedAt,
    isError ? () => void refetch({ cancelRefetch: false }) : undefined,
  );
  const { isEnterprise } = useEdition();
  const [isDirty, setIsDirty] = useState(false);
  const blocker = useUnsavedGuard(isDirty);

  const handleDirtyChange = useCallback((dirty: boolean) => setIsDirty(dirty), []);

  // Explicit ``readonly TabKey[]`` annotation prevents TS from narrowing
  // ``.filter(t => t !== 'appearance')`` to ``Exclude<TabKey, 'appearance'>[]``,
  // which would then reject ``.includes(tab as TabKey)`` below when the
  // runtime value actually is ``'appearance'``.
  const visibleTabs: readonly TabKey[] = isEnterprise
    ? ALL_TAB_KEYS
    : ALL_TAB_KEYS.filter(t => t !== 'appearance');
  const activeTab = (tab && visibleTabs.includes(tab as TabKey) ? tab : null) as TabKey | null;

  // A save keeps running when the admin changes tab, so Save stays disabled
  // there. Its error belongs to the tab that sent it only.
  const [sentFromTab, setSentFromTab] = useState<TabKey | null>(null);
  const errorTab = sentFromTab === activeTab;
  // Retired field refusals are tied to the error object they came from, and
  // live here so they stay retired when the tab remounts.
  const [dismissed, setDismissed] = useState<{ error: unknown; keys: readonly string[] }>({
    error: undefined,
    keys: [],
  });
  const dismissFieldErrors = useCallback(
    (keys: readonly string[]) =>
      setDismissed((prev) => ({
        error: updateMutation.error,
        keys: [...(prev.error === updateMutation.error ? prev.keys : []), ...keys],
      })),
    [updateMutation.error],
  );
  const [pendingReset, setPendingReset] = useState<{
    key: string;
    answer: (confirmed: boolean) => void;
  } | null>(null);

  if (!activeTab) {
    return <Navigate to="/admin/settings/general" replace />;
  }

  const envOnly = configMode?.env_only ?? allSettings?.env_only ?? false;

  function handleSave(changes: Record<string, unknown>) {
    setSentFromTab(activeTab);
    return updateMutation.mutateAsync(changes).then(
      () => true,
      () => false,
    );
  }

  function sendReset(key: string) {
    return resetMutation.mutateAsync([key]).then(
      () => true,
      () => false,
    );
  }

  function handleReset(key: string) {
    if (!Object.hasOwn(RESET_WARNINGS, key)) return sendReset(key);
    return new Promise<boolean>((answer) => setPendingReset({ key, answer })).then(
      (confirmed) => confirmed && sendReset(key),
    );
  }

  function answerReset(confirmed: boolean) {
    pendingReset?.answer(confirmed);
    setPendingReset(null);
  }

  if (isLoading) {
    return (
      <>
        <PageHeader
          title={t(TAB_LABELS[activeTab], activeTab)}
          breadcrumbs={[
            { label: t('common:adminNav.admin'), to: '/admin' },
            { label: t('settings.page.title', 'Settings'), to: '/admin/settings/general' },
          ]}
        />
        <div className="space-y-4">
          <Skeleton className="h-10 w-96" />
          <Skeleton className="h-64 w-full" />
        </div>
      </>
    );
  }

  // A failed background refetch keeps the cached settings; unmounting the tab
  // would throw away the draft the user is still editing.
  if (isError && !allSettings) {
    return (
      <>
        <PageHeader
          title={t(TAB_LABELS[activeTab], activeTab)}
          breadcrumbs={[
            { label: t('common:adminNav.admin'), to: '/admin' },
            { label: t('settings.page.title', 'Settings'), to: '/admin/settings/general' },
          ]}
        />
        <div className="rounded-lg border border-destructive/50 bg-destructive/10 p-4 text-sm text-destructive">
          {t('settings.page.loadFailed', { message: error?.message ?? t('settings.page.unknownError') })}
        </div>
      </>
    );
  }

  const tabs = allSettings?.tabs ?? {};
  const TabComponent = TAB_COMPONENTS[activeTab];

  return (
    <>
      <PageHeader
        title={t(TAB_LABELS[activeTab], activeTab)}
        breadcrumbs={[
          { label: t('common:adminNav.admin'), to: '/admin' },
          { label: t('settings.page.title', 'Settings'), to: '/admin/settings/general' },
        ]}
      />

      <div className="space-y-6">
        <EnvOnlyBanner />

        <SettingsResets.Provider value={resets}>
          <TabComponent
            settings={tabs[activeTab] ?? []}
            envOnly={envOnly}
            onSave={handleSave}
            onReset={handleReset}
            isSaving={updateMutation.isPending}
            settingsUpdatedAt={dataUpdatedAt}
            saveFailed={errorTab && updateMutation.isError}
            saveError={errorTab ? updateMutation.error : undefined}
            dismissedFieldKeys={dismissed.error === updateMutation.error ? dismissed.keys : []}
            onDismissFieldErrors={dismissFieldErrors}
            onDirtyChange={handleDirtyChange}
          />
        </SettingsResets.Provider>
      </div>

      <ResetConfirmDialog
        setting={pendingReset && {
          key: pendingReset.key,
          value: undefined,
          ...Object.values(allSettings?.tabs ?? {}).flat().find((item) => item.key === pendingReset.key),
        }}
        title={pendingReset?.key === 'role_permissions' ? t('settings.resetConfirm.rolePermissionsTitle') : undefined}
        warning={pendingReset ? t(RESET_WARNINGS[pendingReset.key]) : ''}
        onAnswer={answerReset}
      />

      {/* Unsaved changes navigation guard: a modal AlertDialog forcing an
          explicit Stay/Leave, like DatasetPage, so a backdrop click can't
          silently discard it. */}
      <AlertDialog open={blocker.state === 'blocked'} onOpenChange={() => blocker.reset?.()}>
        <AlertDialogContent size="sm">
          <AlertDialogHeader>
            <AlertDialogTitle>{t('settings.unsaved.title')}</AlertDialogTitle>
            <AlertDialogDescription>{t('settings.unsaved.description')}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel onClick={() => blocker.reset?.()}>
              {t('settings.unsaved.stay')}
            </AlertDialogCancel>
            <AlertDialogAction variant="destructive" onClick={() => blocker.proceed?.()}>
              {t('settings.unsaved.leave')}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  );
}
