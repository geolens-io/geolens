import { Fragment, useEffect, useRef, useState, type KeyboardEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { Link, useSearchParams } from 'react-router';
import { ChevronDown, ChevronRight } from 'lucide-react';
import { useAuditLogs, useUserNames } from '@/hooks/use-admin';
import { usePermissions } from '@/hooks/use-permissions';
import { formatDateTimeSmart } from '@/lib/format';
import { paginationRange } from '@/lib/pagination';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Badge } from '@/components/ui/badge';
import { Card, CardAction, CardContent, CardHeader } from '@/components/ui/card';
import { Table, TableHeader, TableBody, TableRow, TableHead, TableCell } from '@/components/ui/table';
import { DataTablePagination } from './DataTablePagination';
import { SortableColumnHeader, type SortDirection } from './SortableColumnHeader';
import { DataTableSearch } from './DataTableSearch';
import { DataTableSkeleton } from './DataTableSkeleton';
import { ExportSplitButton } from './ExportSplitButton';
import { FilterSelect } from './FilterSelect';
import { ErrorState } from '@/components/layout/ErrorState';
import type { AuditLogResponse } from '@/types/api';

const PAGE_SIZE = 25;
const UUID_PATTERN = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i;

/** Mirrors the AuditSortField allowlist on GET /admin/audit-logs/. Resource
 *  name and resource id are absent by design: the name is resolved per page
 *  AFTER the query returns, and the id is an opaque uuid nobody orders by.
 *  A header for the name would sort only the visible page, which looks
 *  correct and is not. */
const SORTABLE_FIELDS = [
  'created_at',
  'username',
  'action',
  'resource_type',
  'ip_address',
] as const;
type SortField = (typeof SORTABLE_FIELDS)[number];

const DEFAULT_SORT: SortField = 'created_at';
const DEFAULT_ORDER: SortDirection = 'desc';

function parseSortField(raw: string | null): SortField {
  return SORTABLE_FIELDS.includes(raw as SortField) ? (raw as SortField) : DEFAULT_SORT;
}

function parseSortOrder(raw: string | null): SortDirection {
  return raw === 'desc' || raw === 'asc' ? raw : DEFAULT_ORDER;
}

// Resource types with a frontend detail route the name can link to.
const RESOURCE_ROUTES: Record<string, string> = {
  dataset: '/datasets',
  map: '/maps',
  collection: '/collections',
};

// Canonical action strings emitted by audited application paths, kept as the
// exact stored values so operators can correlate filters with API responses
// and SIEM rules. Maintained by hand against the backend registry
// (backend/app/modules/audit/actions.py, enforced there by
// test_audit_action_registry.py). The `layer.*` entries are column changes;
// adding, removing or reordering a map's layers in the builder writes to map
// edit history, not audit_logs.
const CURRENT_AUDIT_ACTIONS = [
  'api_key.create',
  'api_key.revoke',
  'arcgis_signin',
  'attribute.edit',
  'attribute.reset',
  'audit.export',
  'audit.prune',
  'collection.add_datasets',
  'collection.create',
  'collection.delete',
  'collection.remove_dataset',
  'collection.update',
  'config_export',
  'config_import',
  'connector.discover',
  'connector.ingest_dispatch',
  'dataset.binding_repair',
  'dataset.create',
  'dataset.delete',
  'dataset.download_cog',
  'dataset.export',
  'dataset.pointcloud_read',
  'dataset.previous_version_detached',
  'dataset.previous_version_dropped',
  'dataset.restore',
  'dataset.retention_prune',
  'dataset.transfer_owner',
  'dataset.view',
  'embed_token.bulk_revoke',
  'embed_token.create',
  'embed_token.revoke',
  'embed_token.update',
  'embedding.backfill',
  'feature.bulk_delete',
  'feature.bulk_insert',
  'feature.delete',
  'feature.insert',
  'feature.replace',
  'feature.update',
  'group.add_members',
  'group.create',
  'group.delete',
  'group.remove_member',
  'group.rename',
  'job.archive_release',
  'job.archive_retry',
  'job.cancel',
  'job.cleanup_stale',
  'job.retry',
  'layer.add_column',
  'layer.alter_column_type',
  'layer.drop_column',
  'layer.rename_column',
  'map.admin_share_revoke',
  'map.add_layer',
  'map.bulk_remove_layers',
  'map.create',
  'map.delete',
  'map.duplicate',
  'map.import_arcgis_webmap',
  'map.import_style',
  'map.patch_layers',
  'map.remove_layer',
  'map.repair_stored_layers',
  'map.revoke_share',
  'map.share',
  'map.transfer_owner',
  'map.update',
  'map.update_share_token',
  'metadata.edit',
  'notification.test_sent',
  'oauth.login.failure',
  'oauth.login.init',
  'oauth.login.success',
  // The IdP group-role mapping is applied on every OAuth login,
  // so a role can move without an admin touching it. These two are how that
  // shows up here.
  'oauth.role.change_refused',
  'oauth.role.changed',
  'oauth_provider.create',
  'oauth_provider.delete',
  'oauth_provider.update',
  'preview_service_layer',
  'probe_service',
  'query.execute',
  'query.reject',
  'refresh.abandoned',
  'refresh.blocked',
  'refresh.cancelled',
  'refresh.dispatch',
  'refresh.failed',
  'refresh.succeeded',
  'reset',
  'reupload.commit',
  'stac_connect',
  'stac_import',
  'story.create',
  'story.delete',
  'story.duplicate',
  'story.publish',
  'story.update',
  'update',
  'user.approve',
  'user.change_password',
  'user.change_password.throttled',
  'user.convert_saml_to_local',
  'user.create',
  'user.deactivate',
  'user.delete',
  'user.export',
  'user.login.failure',
  'user.login.success',
  'user.login.throttled',
  'user.logout',
  'user.password_reset',
  'user.register',
  'user.reject',
  'user.update',
  'user.verify_email',
  'workspace_export.downloaded',
  'workspace_export.expired',
  'workspace_export.failed',
  'workspace_export.finished',
  'workspace_export.refused',
  'workspace_export.requested',
  'workspace_export.started',
  'workspace_import.failed',
  'workspace_import.refused',
] as const;

function ResourceName({ log }: { log: AuditLogResponse }) {
  const route = log.resource_type ? RESOURCE_ROUTES[log.resource_type] : undefined;
  return log.resource_name && log.resource_id && route ? (
    <Link to={`${route}/${log.resource_id}`} className="text-primary hover:underline" title={log.resource_name}>
      {log.resource_name}
    </Link>
  ) : (
    <span title={log.resource_name ?? undefined}>{log.resource_name ?? '-'}</span>
  );
}

export function AuditLogViewer() {
  const { t } = useTranslation('admin');
  const { can } = usePermissions();
  const canSelectUser = can('manage_users');
  // Sort lives in the URL so a sorted view is shareable. Sort clicks REPLACE
  // the history entry: pushing would make five header clicks cost five Back
  // presses to leave the page, and it matches JobList's replace-on-refinement
  // pattern. The trade is that Back leaves the page instead of stepping
  // through orderings. An unrecognised ?sort= falls back to the default; the
  // API refuses it independently.
  const [searchParams, setSearchParams] = useSearchParams();
  const sortField = parseSortField(searchParams.get('sort'));
  const sortOrder = parseSortOrder(searchParams.get('order'));
  const [action, setAction] = useState('');
  const [userId, setUserId] = useState('');
  const [selectedUserId, setSelectedUserId] = useState('');
  const [userSearch, setUserSearch] = useState('');
  const [resourceType, setResourceType] = useState('');
  const [resourceId, setResourceId] = useState('');
  const [dateFrom, setDateFrom] = useState('');
  const [dateTo, setDateTo] = useState('');
  const [page, setPage] = useState(0);
  const [expandedId, setExpandedId] = useState<string | null>(null);
  const [searchQuery, setSearchQuery] = useState('');
  const toggleRefs = useRef<Record<string, HTMLButtonElement | null>>({});

  function handleSort(field: string) {
    // Compare against the EFFECTIVE field, not the raw param: with no ?sort=
    // the Timestamp column already renders as the active descending sort, so
    // clicking it must flip to ascending rather than re-assert descending.
    const next = sortField === field && sortOrder === 'asc' ? 'desc' : 'asc';
    setSearchParams(
      (params) => {
        params.set('sort', field);
        params.set('order', next);
        return params;
      },
      { replace: true },
    );
    // A new ordering renumbers every page, so page 3 of the old sort names
    // different rows under the new one.
    setPage(0);
  }

  // The column the list is sorted by stays on screen, so its header shows the order.
  const narrowClass = (field: SortField) => (sortField === field ? undefined : 'max-xl:hidden');

  const skip = page * PAGE_SIZE;
  const { data: userNames } = useUserNames({ enabled: canSelectUser });
  const normalizedUserId = userId.trim();
  const normalizedResourceId = resourceId.trim();
  const userIdInvalid = normalizedUserId !== '' && !UUID_PATTERN.test(normalizedUserId);
  const resourceIdInvalid = normalizedResourceId !== '' && !UUID_PATTERN.test(normalizedResourceId);
  const filtersValid = !userIdInvalid && !resourceIdInvalid;
  const userIdFilter = normalizedUserId || selectedUserId || undefined;
  const resourceIdFilter = normalizedResourceId || undefined;

  const {
    data: queryData,
    isLoading: queryIsLoading,
    error: queryError,
    refetch,
  } = useAuditLogs({
    user_id: userIdFilter,
    action: action || undefined,
    resource_type: resourceType || undefined,
    resource_id: resourceIdFilter,
    date_from: dateFrom || undefined,
    date_to: dateTo || undefined,
    search: searchQuery || undefined,
    skip,
    limit: PAGE_SIZE,
    sort: sortField,
    order: sortOrder,
  }, { enabled: filtersValid });
  // keepPreviousData must not leave a broad prior result visible beside an
  // invalid, visibly populated identity filter.
  const data = filtersValid ? queryData : undefined;
  const isLoading = filtersValid && queryIsLoading;
  const error = filtersValid ? queryError : null;

  const { totalPages, rangeStart, rangeEnd } = paginationRange(data?.total ?? 0, page, PAGE_SIZE);
  const visibleLogIds = data?.logs?.map((log) => log.id) ?? [];
  const [focusedToggleId, setFocusedToggleId] = useState<string | null>(null);

  useEffect(() => {
    const nextVisibleLogIds = data?.logs?.map((log) => log.id) ?? [];
    setFocusedToggleId((current) => {
      if (nextVisibleLogIds.length === 0) return null;
      return current && nextVisibleLogIds.includes(current) ? current : nextVisibleLogIds[0];
    });
  }, [data?.logs]);

  function clearFilters() {
    setAction('');
    setUserId('');
    setSelectedUserId('');
    setUserSearch('');
    setResourceType('');
    setResourceId('');
    setDateFrom('');
    setDateTo('');
    setPage(0);
    setSearchQuery('');
  }

  function moveDisclosureFocus(currentId: string, key: 'ArrowDown' | 'ArrowUp' | 'Home' | 'End') {
    if (visibleLogIds.length === 0) return;

    const currentIndex = visibleLogIds.indexOf(currentId);
    if (currentIndex === -1) return;

    let nextIndex = currentIndex;
    if (key === 'ArrowDown') {
      nextIndex = Math.min(currentIndex + 1, visibleLogIds.length - 1);
    } else if (key === 'ArrowUp') {
      nextIndex = Math.max(currentIndex - 1, 0);
    } else if (key === 'Home') {
      nextIndex = 0;
    } else if (key === 'End') {
      nextIndex = visibleLogIds.length - 1;
    }

    const nextId = visibleLogIds[nextIndex];
    setFocusedToggleId(nextId);
    toggleRefs.current[nextId]?.focus();
  }

  function handleDisclosureKeyDown(
    event: KeyboardEvent<HTMLButtonElement>,
    logId: string,
  ) {
    if (
      event.key !== 'ArrowDown' &&
      event.key !== 'ArrowUp' &&
      event.key !== 'Home' &&
      event.key !== 'End'
    ) {
      return;
    }

    event.preventDefault();
    moveDisclosureFocus(event.currentTarget.dataset.logId ?? logId, event.key);
  }

  return (
    <Card>
      <CardHeader>
        <CardAction className="flex items-center gap-2">
          <ExportSplitButton
            disabled={!filtersValid}
            filters={{
              user_id: userIdFilter,
              action: action || undefined,
              resource_type: resourceType || undefined,
              resource_id: resourceIdFilter,
              date_from: dateFrom || undefined,
              date_to: dateTo || undefined,
              search: searchQuery || undefined,
            }}
          />
          <DataTableSearch
            value={searchQuery}
            onChange={(v) => { setSearchQuery(v); setPage(0); }}
            placeholder={t('audit.searchPlaceholder')}
          />
        </CardAction>
      </CardHeader>
      <CardContent className="space-y-4">
        {/* Filters */}
        <div className="flex flex-wrap items-end gap-3">
          <FilterSelect
            label={t('audit.filters.action')}
            value={action}
            onChange={(v) => { setAction(v); setPage(0); }}
            options={[
              { value: '', label: t('audit.filters.allActions') },
              ...CURRENT_AUDIT_ACTIONS.map((value) => ({ value, label: value })),
            ]}
          />
          {canSelectUser && (
            <>
              <div>
                <label htmlFor="audit-user-search" className="mb-1 block text-xs text-muted-foreground">
                  {t('audit.filters.searchUsers')}
                </label>
                <Input
                  id="audit-user-search"
                  type="search"
                  value={userSearch}
                  onChange={(e) => setUserSearch(e.target.value)}
                  placeholder={t('audit.filters.searchUsersPlaceholder')}
                  className="h-8 w-44"
                />
              </div>
              <FilterSelect
                label={t('audit.filters.user')}
                value={selectedUserId}
                onChange={(value) => { setSelectedUserId(value); setUserId(''); setPage(0); }}
                options={[
                  { value: '', label: t('audit.filters.allUsers') },
                  ...(userNames?.filter((user) => user.username.toLocaleLowerCase().includes(userSearch.toLocaleLowerCase()) || user.id === selectedUserId)
                    .map((user) => ({ value: user.id, label: user.username })) ?? []),
                ]}
              />
            </>
          )}
          <div>
            <label className="mb-1 block text-xs text-muted-foreground">
              {t('audit.filters.userId')}
            </label>
            <Input
              aria-label={t('audit.filters.userId')}
              aria-invalid={userIdInvalid}
              aria-describedby={userIdInvalid ? 'audit-user-id-error' : undefined}
              value={userId}
              onChange={(e) => { setUserId(e.target.value); setSelectedUserId(''); setPage(0); }}
              placeholder={t('audit.filters.uuidPlaceholder')}
              className="h-8 w-52"
            />
            {userIdInvalid && (
              <p id="audit-user-id-error" className="mt-1 text-xs text-destructive">
                {t('audit.filters.invalidUuid')}
              </p>
            )}
          </div>
          <div>
            <label className="mb-1 block text-xs text-muted-foreground">
              {t('audit.filters.resourceType')}
            </label>
            <Input
              aria-label={t('audit.filters.resourceType')}
              value={resourceType}
              onChange={(e) => { setResourceType(e.target.value); setPage(0); }}
              placeholder={t('audit.filters.resourceTypePlaceholder')}
              className="h-8 w-40"
            />
          </div>
          <div>
            <label className="mb-1 block text-xs text-muted-foreground">
              {t('audit.filters.resourceId')}
            </label>
            <Input
              aria-label={t('audit.filters.resourceId')}
              aria-invalid={resourceIdInvalid}
              aria-describedby={resourceIdInvalid ? 'audit-resource-id-error' : undefined}
              value={resourceId}
              onChange={(e) => { setResourceId(e.target.value); setPage(0); }}
              placeholder={t('audit.filters.uuidPlaceholder')}
              className="h-8 w-52"
            />
            {resourceIdInvalid && (
              <p id="audit-resource-id-error" className="mt-1 text-xs text-destructive">
                {t('audit.filters.invalidUuid')}
              </p>
            )}
          </div>
          <div>
            <label className="mb-1 block text-xs text-muted-foreground">
              {t('audit.filters.from')}
            </label>
            <Input
              type="date"
              aria-label={t('audit.filters.from')}
              value={dateFrom}
              onChange={(e) => {
                setDateFrom(e.target.value);
                setPage(0);
              }}
              className="h-8 w-40"
            />
          </div>
          <div>
            <label className="mb-1 block text-xs text-muted-foreground">
              {t('audit.filters.to')}
            </label>
            <Input
              type="date"
              aria-label={t('audit.filters.to')}
              value={dateTo}
              onChange={(e) => {
                setDateTo(e.target.value);
                setPage(0);
              }}
              className="h-8 w-40"
            />
          </div>
          <Button variant="ghost" size="sm" onClick={clearFilters}>
            {t('audit.filters.clear')}
          </Button>
        </div>

        {/* Error */}
        {error && (
          <ErrorState message={t('audit.errorLoading', { message: error.message })} onRetry={() => refetch()} />
        )}

        {/* Loading skeleton */}
        {isLoading && !data ? (
          <Table aria-label={t('audit.title')}>
            <TableHeader>
              <TableRow>
                <TableHead className="w-12">
                  <span className="sr-only">{t('audit.table.details', { defaultValue: 'Details' })}</span>
                </TableHead>
                <TableHead>{t('audit.table.timestamp')}</TableHead>
                <TableHead>{t('audit.table.user')}</TableHead>
                <TableHead>{t('audit.table.action')}</TableHead>
                <TableHead className={narrowClass('resource_type')}>{t('audit.table.resource')}</TableHead>
                <TableHead className="max-xl:hidden">{t('audit.table.resourceName')}</TableHead>
                <TableHead className="max-xl:hidden">{t('audit.table.resourceId')}</TableHead>
                <TableHead className={narrowClass('ip_address')}>{t('audit.table.ipAddress')}</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              <DataTableSkeleton columns={[
                { width: 'w-8' },
                { width: 'w-28' },
                { width: 'w-20' },
                { width: 'w-24', rounded: true },
                { width: 'w-16', cellClassName: narrowClass('resource_type') },
                { width: 'w-24', cellClassName: 'max-xl:hidden' },
                { width: 'w-20', cellClassName: 'max-xl:hidden' },
                { width: 'w-24', cellClassName: narrowClass('ip_address') },
              ]} />
            </TableBody>
          </Table>
        ) : data ? (
          <>
            {data.logs.length === 0 ? (
              <p className="py-8 text-center text-sm text-muted-foreground">
                {t('audit.noLogs')}
              </p>
            ) : (
              <>
                <p className="text-xs text-muted-foreground">
                  {t('audit.table.keyboardHint', {
                    defaultValue: 'Tab to the details control, then use Up and Down arrows to move between rows.',
                  })}
                </p>
                <Table aria-label={t('audit.title')} containerFocusable={false} className="max-xl:[&_td]:px-2 max-xl:[&_th]:px-2">
                <TableHeader>
                  <TableRow>
                    {/* The disclosure column has no data to order by. */}
                    <TableHead className="w-12">
                      <span className="sr-only">{t('audit.table.details', { defaultValue: 'Details' })}</span>
                    </TableHead>
                    <SortableColumnHeader
                      label={t('audit.table.timestamp')}
                      field="created_at"
                      activeField={sortField}
                      direction={sortOrder}
                      onSort={handleSort}
                    />
                    <SortableColumnHeader
                      label={t('audit.table.user')}
                      field="username"
                      activeField={sortField}
                      direction={sortOrder}
                      onSort={handleSort}
                    />
                    <SortableColumnHeader
                      label={t('audit.table.action')}
                      field="action"
                      activeField={sortField}
                      direction={sortOrder}
                      onSort={handleSort}
                    />
                    <SortableColumnHeader
                      className={narrowClass('resource_type')}
                      label={t('audit.table.resource')}
                      field="resource_type"
                      activeField={sortField}
                      direction={sortOrder}
                      onSort={handleSort}
                    />
                    {/* Resource name and id are intentionally not sortable —
                        see SORTABLE_FIELDS. */}
                    <TableHead className="max-xl:hidden">{t('audit.table.resourceName')}</TableHead>
                    <TableHead className="max-xl:hidden">{t('audit.table.resourceId')}</TableHead>
                    <SortableColumnHeader
                      className={narrowClass('ip_address')}
                      label={t('audit.table.ipAddress')}
                      field="ip_address"
                      activeField={sortField}
                      direction={sortOrder}
                      onSort={handleSort}
                    />
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {(data?.logs ?? []).map((log) => (
                    <Fragment key={log.id}>
                      <TableRow
                        data-state={expandedId === log.id ? 'selected' : undefined}
                        // The resource link needs the lighter fill to keep 4.5:1.
                        className="data-[state=selected]:bg-muted/50"
                      >
                        <TableCell>
                          <Button
                            type="button"
                            variant="ghost"
                            size="icon-sm"
                            data-testid="audit-details-toggle"
                            data-log-id={log.id}
                            aria-expanded={expandedId === log.id}
                            aria-label={
                              expandedId === log.id
                                ? t('audit.hideDetails', {
                                    defaultValue: 'Hide details for {{action}}',
                                    action: log.action,
                                  })
                                : t('audit.showDetails', {
                                    defaultValue: 'Show details for {{action}}',
                                    action: log.action,
                                  })
                            }
                            onClick={() =>
                              setExpandedId(expandedId === log.id ? null : log.id)
                            }
                            onFocus={() => setFocusedToggleId(log.id)}
                            onKeyDown={(event) => handleDisclosureKeyDown(event, log.id)}
                            tabIndex={focusedToggleId === log.id ? 0 : -1}
                            ref={(node) => {
                              toggleRefs.current[log.id] = node;
                            }}
                          >
                            {expandedId === log.id ? (
                              <ChevronDown className="size-4" />
                            ) : (
                              <ChevronRight className="size-4 rtl-mirror" />
                            )}
                          </Button>
                        </TableCell>
                        <TableCell className="whitespace-nowrap">
                          {formatDateTimeSmart(log.created_at)}
                        </TableCell>
                        <TableCell>
                          {log.username ?? '-'}
                        </TableCell>
                        <TableCell>
                          <Badge variant="outline" className="text-xs">
                            {log.action}
                          </Badge>
                          {(log.resource_type || log.resource_name) && (
                            <div data-testid="audit-resource-compact" className="mt-1 max-w-40 truncate text-xs text-muted-foreground xl:hidden">
                              {log.resource_type}
                              {log.resource_type && log.resource_name && ' · '}
                              {log.resource_name && <ResourceName log={log} />}
                            </div>
                          )}
                        </TableCell>
                        <TableCell className={narrowClass('resource_type')}>
                          {log.resource_type ?? '-'}
                        </TableCell>
                        <TableCell className="max-w-48 truncate max-xl:hidden">
                          <ResourceName log={log} />
                        </TableCell>
                        <TableCell
                          className="font-mono text-xs max-xl:hidden"
                          title={log.resource_id ?? undefined}
                        >
                          {log.resource_id
                            ? log.resource_id.slice(0, 8) + '...'
                            : '-'}
                        </TableCell>
                        <TableCell className={narrowClass('ip_address')}>{log.ip_address ?? '-'}</TableCell>
                      </TableRow>
                      {expandedId === log.id && (
                        <TableRow>
                          <TableCell colSpan={8}>
                            <div className="rounded-md bg-muted/50 p-3">
                              <dl className="mb-2 grid grid-cols-[auto_1fr] gap-x-3 gap-y-0.5 whitespace-normal break-all text-xs xl:hidden">
                                <dt className="text-muted-foreground">{t('audit.table.resourceId')}</dt>
                                <dd className="font-mono">{log.resource_id ?? '-'}</dd>
                                <dt className="text-muted-foreground">{t('audit.table.ipAddress')}</dt>
                                <dd>{log.ip_address ?? '-'}</dd>
                              </dl>
                              <p className="mb-1 text-xs font-medium text-muted-foreground">
                                {t('audit.detailsDescription', { defaultValue: 'Expanded log details' })}
                              </p>
                              <pre className="overflow-x-auto text-xs">
                                {JSON.stringify(log.details ?? {}, null, 2)}
                              </pre>
                            </div>
                          </TableCell>
                        </TableRow>
                      )}
                    </Fragment>
                  ))}
                </TableBody>
                </Table>
              </>
            )}

            <DataTablePagination
              page={page}
              totalPages={totalPages}
              rangeStart={rangeStart}
              rangeEnd={rangeEnd}
              total={data.total}
              onPageChange={setPage}
            />
          </>
        ) : null}
      </CardContent>
    </Card>
  );
}
