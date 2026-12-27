import { useCallback, useEffect, useState } from 'react';
import { useSearchParams } from 'react-router';
import { releaseTerminalImportSession } from '@/components/import/start-again';
import { useTranslation } from 'react-i18next';
import { Upload, Link, Database, Globe, Satellite, DatabaseZap } from 'lucide-react';
import { PageHeader } from '@/components/layout/PageHeader';
import { LoadingState } from '@/components/layout/LoadingState';
import { PageShell } from '@/components/layout/PageShell';
import { AppErrorBoundary } from '@/components/error';
import { UploadForm } from '@/components/import/UploadForm';
import { UrlImportForm } from '@/components/import/UrlImportForm';
import { RegisterForm } from '@/components/import/RegisterForm';
import { ServiceUrlForm } from '@/components/import/ServiceUrlForm';
import { StacImportForm } from '@/components/import/StacImportForm';
import { DatabaseImportForm } from '@/components/import/DatabaseImportForm';
import { useDatabaseConnections } from '@/components/import/hooks/use-ingest';
import { WorkflowRail } from '@/components/import/WorkflowRail';
import { useDocumentTitle } from '@/hooks/use-document-title';
import { usePermissions } from '@/hooks/use-permissions';
import { useSettingsAdmin } from '@/hooks/use-settings-admin';
import type { Capability } from '@/lib/capabilities';
import { Button } from '@/components/ui/button';
import { cn } from '@/lib/utils';
import type { BatchPhase, DataKind } from '@/types/api';

type Tab = 'upload' | 'url' | 'register' | 'service' | 'stac' | 'database';

// `needs` lists the rights the server asks for along the whole import.
const MODE_TABS: { value: Tab; icon: typeof Upload; labelKey: string; needs: Capability[] }[] = [
  { value: 'upload', icon: Upload, labelKey: 'tabs.upload', needs: ['upload'] },
  // URL variant of upload — server-side fetch into staging.
  { value: 'url', icon: Link, labelKey: 'tabs.url', needs: ['upload'] },
  { value: 'register', icon: Database, labelKey: 'tabs.register', needs: [] },
  { value: 'service', icon: Globe, labelKey: 'tabs.service', needs: ['create_layers', 'upload'] },
  { value: 'stac', icon: Satellite, labelKey: 'tabs.stac', needs: ['create_layers'] },
  { value: 'database', icon: DatabaseZap, labelKey: 'tabs.database', needs: ['create_layers'] },
];

function revealSource(button: HTMLButtonElement) {
  button.scrollIntoView?.({ block: 'nearest', inline: 'nearest' });
}

export function ImportPage() {
  const { t } = useTranslation('import');
  // A "Start again" link from Admin Jobs opens the URL or service tab with its URL.
  const [searchParams] = useSearchParams();
  const tabParam = searchParams.get('tab');
  const restartTab = tabParam === 'url' || tabParam === 'service' ? tabParam : null;
  // null while a retained import session's job is being looked up.
  const [prefillUrl, setPrefillUrl] = useState<string | null>(restartTab ? null : '');
  const requestedUrl = searchParams.get('url') ?? '';
  useEffect(() => {
    if (!restartTab) return;
    let cancelled = false;
    // An active import keeps the form; the link's URL is dropped.
    void releaseTerminalImportSession(restartTab).then((released) => {
      if (!cancelled) setPrefillUrl(released ? requestedUrl : '');
    });
    return () => {
      cancelled = true;
    };
    // Decided once per arrival; later URL edits in the address bar don't redo it.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  const [chosenTab, setActiveTab] = useState<Tab>(
    tabParam === 'url' || tabParam === 'service' ? tabParam : 'upload',
  );
  const [uploadPhase, setUploadPhase] = useState<BatchPhase>('idle');
  const [uploadOutcome, setUploadOutcome] = useState<{ state: 'complete' | 'partial' | null; kinds: DataKind[] }>({ state: null, kinds: [] });
  const handlePhaseChange = useCallback((phase: BatchPhase) => {
    setUploadPhase(phase);
    if (phase !== 'tracking') setUploadOutcome({ state: null, kinds: [] });
  }, []);
  const handleOutcomeChange = useCallback((state: 'complete' | 'partial' | null, kinds: DataKind[]) => {
    setUploadOutcome({ state, kinds });
  }, []);
  useDocumentTitle(t('common:pageTitle.import'));
  // Registering an existing table is an administrator task on the server.
  const canRegisterTables = useSettingsAdmin();
  const { data: databaseConnections, isError: connectionsFailed, refetch: refetchConnections } =
    useDatabaseConnections();
  const hasDatabaseConnections = (databaseConnections?.length ?? 0) > 0;
  const { can } = usePermissions();
  const modeTabs = MODE_TABS.filter(
    (tab) =>
      tab.needs.every(can) &&
      (tab.value !== 'register' || canRegisterTables) &&
      (tab.value !== 'database' || hasDatabaseConnections),
  );
  const activeTab = modeTabs.some((tab) => tab.value === chosenTab) ? chosenTab : modeTabs[0]?.value;

  return (
    <PageShell>
      <PageHeader
        title={t('title', { defaultValue: 'Bring data into the atlas' })}
        description={t('pageDescription', {
          defaultValue:
            'Upload files, register tables from your Postgres, or connect a remote service. GeoLens detects geometry, schema, and CRS, then makes it queryable, styleable, and embeddable.',
        })}
      />

      {/* Mode tabs */}
      <nav
        aria-label={t('tabs.label', { defaultValue: 'Import sources' })}
        className="max-w-full overflow-x-auto"
      >
        <div className="inline-flex min-w-max border-b border-border">
          {modeTabs.map(({ value, icon: Icon, labelKey }) => (
            <button
              key={value}
              type="button"
              onFocus={(event) => revealSource(event.currentTarget)}
              onClick={(event) => {
                revealSource(event.currentTarget);
                setActiveTab(value);
                if (value !== 'upload') {
                  setUploadPhase('idle');
                  setUploadOutcome({ state: null, kinds: [] });
                }
              }}
              aria-current={activeTab === value ? 'page' : undefined}
              className={cn(
                'inline-flex scroll-mx-px items-center gap-2 border-b-2 px-4 pb-3 pt-3 text-sm font-medium transition-colors',
                'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-inset',
                activeTab === value
                  ? 'border-primary text-foreground'
                  : 'border-transparent text-muted-foreground hover:text-foreground',
              )}
            >
              <Icon
                className={cn(
                  'size-4',
                  activeTab === value ? 'text-primary' : 'text-muted-foreground',
                )}
              />
              {t(labelKey)}
            </button>
          ))}
        </div>
      </nav>

      {connectionsFailed && (
        <div role="alert" className="flex items-center gap-3 text-sm text-muted-foreground">
          <span>{t('capabilitiesFailed')}</span>
          <Button variant="outline" size="sm" onClick={() => void refetchConnections()}>
            {t('capabilitiesRetry')}
          </Button>
        </div>
      )}

      {/* Two-column layout */}
      <div className="grid grid-cols-1 gap-6 pb-12 xl:grid-cols-[1fr_320px]">
        <div className="min-w-0">
          {prefillUrl === null ? (
            <LoadingState />
          ) : (
          <AppErrorBoundary>
            {activeTab === 'upload' && <UploadForm onPhaseChange={handlePhaseChange} onOutcomeChange={handleOutcomeChange} />}
            {activeTab === 'url' && <UrlImportForm initialUrl={tabParam === 'url' ? prefillUrl : ''} />}
            {activeTab === 'register' && canRegisterTables && <RegisterForm />}
            {activeTab === 'service' && <ServiceUrlForm initialUrl={tabParam === 'service' ? prefillUrl : ''} />}
            {activeTab === 'stac' && <StacImportForm />}
            {activeTab === 'database' && hasDatabaseConnections && <DatabaseImportForm />}
          </AppErrorBoundary>
          )}
        </div>
        <WorkflowRail
          mode={activeTab}
          phase={activeTab === 'upload' ? uploadPhase : 'idle'}
          outcome={activeTab === 'upload' ? uploadOutcome.state : null}
          completedKinds={uploadOutcome.kinds}
        />
      </div>
    </PageShell>
  );
}
