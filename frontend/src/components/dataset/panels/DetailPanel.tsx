import { useCallback, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { DatasetResponse } from '@/types/api';
import type { DatasetEditCapabilities } from '@/components/dataset/hooks/use-dataset-edit-capabilities';
import type { PendingDraftField } from '@/components/dataset/hooks/use-draft-editing';
import { useDatasetRefreshRuns, type DatasetRefreshWatch } from '@/components/dataset/hooks/use-dataset';
import { useDatasetSync } from '@/components/dataset/hooks/use-dataset-sync';
import { useEdition } from '@/hooks/use-edition';
import { Tabs, TabsList, TabsTrigger, TabsContent } from '@/components/ui/tabs';
import { OverviewTab } from '../tabs/OverviewTab';
import { MetadataTab } from '../tabs/MetadataTab';
import { useTableDraft } from '../hooks/use-table-draft';
import { DataTab } from '../tabs/DataTab';
import { StructureTab } from '../tabs/StructureTab';
import { SourcePanel, type BlockedRunToAccept } from '../SourcePanel';
import { REFRESHABLE_ORIGINS, SourceRefreshAction } from '../SourceRefreshAction';
import { datasetOrigin } from '../OriginBadge';
import { AccessTab } from '../tabs/AccessTab';
import { RetentionCard } from '../RetentionCard';

interface DetailPanelProps {
  dataset: DatasetResponse;
  canEdit: boolean;
  /** Gates geometry, cell and column editing (feature-flagged separately from metadata editing). */
  canEditData?: boolean;
  onTableDirtyChange?: (dirty: boolean) => void;
  /** Owner or admin: may list and revoke the dataset's write keys. Defaults to `canEdit`. */
  canManageKeys?: boolean;
  canManageRetention?: boolean;
  capabilities: DatasetEditCapabilities;
  activeTab: string;
  onTabChange: (tab: string) => void;
  resolveDraftValue: (field: PendingDraftField) => string;
  stagePendingDraft: (field: PendingDraftField, value: string) => void;
  handleDraftDirtyChange: (field: PendingDraftField, isDirty: boolean) => void;
  handleDraftStart?: (field: PendingDraftField) => void;
  /** A date editor started or stopped holding a text that a save didn't store. */
  onUnsavedChange?: (open: boolean) => void;
  onNavigateToValidationField: (field: string) => void;
  isTableExpanded?: boolean;
  onToggleTableExpand?: () => void;
  /**
   * Owned by the dataset page (useDatasetRefreshWatch) rather than by
   * SourceRefreshAction, because the "sources" tab content unmounts on tab
   * switch (Radix Tabs) and would drop a dispatched run's tracking mid-poll.
   * Required: the only real caller (DatasetPage) always has one; tests that
   * stub SourcePanel out pass a static one.
   */
  refreshWatch: DatasetRefreshWatch;
}

export function DetailPanel(props: DetailPanelProps) {
  const { t } = useTranslation('dataset');
  const {
    dataset,
    canEdit,
    canEditData = canEdit,
    canManageKeys = canEdit,
    canManageRetention = false,
    capabilities,
    activeTab,
    onTabChange,
    resolveDraftValue,
    stagePendingDraft,
    handleDraftDirtyChange,
    handleDraftStart,
    onUnsavedChange,
    onNavigateToValidationField,
    isTableExpanded,
    onToggleTableExpand,
    refreshWatch,
  } = props;

  const recordType = dataset.record_type;
  const isTable = recordType === 'table';
  const isVector = recordType === 'vector_dataset' || isTable || !recordType;

  // Origin PRESENCE isn't the refresh door's gate: `dataset.origin` is the
  // server-computed field (datasetOrigin() is the client-side fallback for older
  // payloads), but an upload or created origin is just as resolvable as a
  // service or postgis one and the endpoint refuses both with 409
  // refresh_not_applicable. REFRESHABLE_ORIGINS is the one place that mirrors
  // the backend's dispatch table.
  const origin = dataset.origin ?? datasetOrigin(dataset);
  const canRefresh = origin != null && REFRESHABLE_ORIGINS.has(origin);
  const [acceptBlockedRun, setAcceptBlockedRun] = useState<BlockedRunToAccept>();
  const { features } = useEdition();
  const scheduledSync = useDatasetSync(dataset.id, features.includes('scheduled_sync'));
  // This observer stays mounted while switching Sources and Data tabs. It shares
  // the refresh-runs cache with the page watch so runs begun by the scheduler
  // are detected even if the source card is not currently mounted.
  useDatasetRefreshRuns(dataset.id, { limit: 1, pollWhenScheduled: Boolean(scheduledSync.data) });

  // Radix unmounts inactive content. Keep only editors with work to recover,
  // including a save that may still return a conflict after switching tabs.
  const [dataDirty, setDataDirty] = useState(false);
  const [structureDirty, setStructureDirty] = useState(false);
  const [groupsDirty, setGroupsDirty] = useState(false);
  useTableDraft(dataDirty || structureDirty || groupsDirty, props.onTableDirtyChange);

  const [heldDates, setHeldDates] = useState(0);
  const trackHeldDate = useCallback((unsaved: boolean) => {
    setHeldDates((n) => n + (unsaved ? 1 : -1));
    onUnsavedChange?.(unsaved);
  }, [onUnsavedChange]);

  const showData = isVector;
  const showStructure = isVector;

  // A deep link can leave activeTab pointing at a tab whose trigger/content are
  // hidden (e.g. ?tab=data on a raster); Radix controlled tabs then render
  // nothing below the tab list. Clamp to Overview when the selected tab isn't
  // visible.
  const hiddenTabs = {
    data: !showData,
    structure: !showStructure,
  } as const;
  const effectiveTab =
    hiddenTabs[activeTab as keyof typeof hiddenTabs] ? 'overview' : activeTab;

  const draftValues = useMemo(() => ({
    lineage_summary: resolveDraftValue('lineage_summary'),
    source_url: resolveDraftValue('source_url'),
    source_organization: resolveDraftValue('source_organization'),
    update_frequency: resolveDraftValue('update_frequency'),
    usage_constraints: resolveDraftValue('usage_constraints'),
    access_constraints: resolveDraftValue('access_constraints'),
    sensitivity_classification: resolveDraftValue('sensitivity_classification'),
    quality_statement: resolveDraftValue('quality_statement'),
    license: resolveDraftValue('license'),
    attribution: resolveDraftValue('attribution'),
  }), [resolveDraftValue]);

  return (
    <Tabs value={effectiveTab} onValueChange={onTabChange}>
      <TabsList
        className="w-full"
        wrapperClassName="sticky top-[calc(3.5rem+env(safe-area-inset-top))] z-20 bg-background border-b"
      >
        <TabsTrigger value="overview">{t('tabs.overview')}</TabsTrigger>
        <TabsTrigger value="metadata">{t('tabs.metadata')}</TabsTrigger>
        {showData && <TabsTrigger value="data">{t('tabs.data')}</TabsTrigger>}
        {showStructure && <TabsTrigger value="structure">{t('tabs.structure')}</TabsTrigger>}
        <TabsTrigger value="sources">{t('tabs.sources')}</TabsTrigger>
        {/* Members tab hidden until collection membership is implemented */}
        <TabsTrigger value="access">{t('tabs.access')}</TabsTrigger>
      </TabsList>

      <TabsContent value="overview" className="space-y-6">
        <OverviewTab
          dataset={dataset}
          canEdit={canEdit}
          capabilities={capabilities}
          summaryValue={resolveDraftValue('summary')}
          onSummaryDraftSave={(value) => stagePendingDraft('summary', value)}
          onSummaryDirtyChange={(isDirty) => handleDraftDirtyChange('summary', isDirty)}
          onSummaryEditStart={() => handleDraftStart?.('summary')}
          onTabChange={onTabChange}
        />
      </TabsContent>

      <TabsContent
        value="metadata"
        forceMount={heldDates > 0 || undefined}
        hidden={effectiveTab !== 'metadata'}
        className="space-y-6"
      >
        <MetadataTab
          dataset={dataset}
          canEdit={canEdit}
          capabilities={capabilities}
          draftValues={draftValues}
          onDraftSave={stagePendingDraft}
          onDraftDirtyChange={handleDraftDirtyChange}
          onDraftStart={handleDraftStart}
          onUnsavedChange={trackHeldDate}
          onNavigateToValidationField={onNavigateToValidationField}
          refreshWatch={refreshWatch}
        />
      </TabsContent>

      {showData && (
        <TabsContent
          value="data"
          forceMount={dataDirty || undefined}
          hidden={effectiveTab !== 'data'}
          className="space-y-6"
        >
          <DataTab
            active={effectiveTab === 'data'}
            onDirtyChange={setDataDirty}
            datasetId={dataset.id}
            // Feature writes refuse a dataset without geometry.
            canEdit={canEditData && dataset.geometry_type != null}
            expanded={isTableExpanded}
            onToggleExpand={onToggleTableExpand}
          />
        </TabsContent>
      )}

      {showStructure && (
        <TabsContent
          value="structure"
          forceMount={structureDirty || undefined}
          hidden={effectiveTab !== 'structure'}
          className="space-y-6"
        >
          <StructureTab
            active={effectiveTab === 'structure'}
            onDirtyChange={setStructureDirty}
            datasetId={dataset.id}
            canEdit={canEdit}
            canEditColumns={canEditData}
            columnInfo={dataset.column_info}
            capability={capabilities.theme_category}
          />
          {effectiveTab === 'structure' && <RetentionCard dataset={dataset} canEdit={canManageRetention} />}
        </TabsContent>
      )}

      <TabsContent value="sources" className="space-y-6">
        <SourcePanel
          dataset={dataset}
          canEdit={canEdit}
          refreshBusy={refreshWatch.isBusy}
          onAcceptBlockedRun={setAcceptBlockedRun}
          onSyncRunDispatched={refreshWatch.trackDispatchedRun}
          actions={
            // A held-back file replacement can be accepted on any dataset,
            // including one with no source to refresh from.
            canEdit && (canRefresh || acceptBlockedRun?.upload)
              ? (
                <SourceRefreshAction
                  dataset={dataset}
                  watch={refreshWatch}
                  showTrigger={canRefresh}
                  acceptBlockedRun={acceptBlockedRun}
                  onAcceptHandled={() => setAcceptBlockedRun(undefined)}
                />
              )
              : undefined
          }
        />
      </TabsContent>

      <TabsContent
        value="access"
        forceMount={groupsDirty || undefined}
        hidden={effectiveTab !== 'access'}
        className="space-y-6"
      >
        <AccessTab
          dataset={dataset}
          canEdit={canEdit}
          canManageKeys={canManageKeys}
          onGroupsDirtyChange={setGroupsDirty}
        />
      </TabsContent>
    </Tabs>
  );
}
