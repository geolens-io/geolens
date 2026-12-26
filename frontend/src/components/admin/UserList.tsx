import { useState } from 'react';
import { useSearchParams } from 'react-router';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import {
  useUserList,
  useApproveUser,
  useRejectUser,
  useDeactivateUser,
} from '@/hooks/use-admin';
import { exportUsersCsv } from '@/api/admin';
import { triggerDownload, datedFilename } from '@/lib/download';
import { formatDate, formatBytes } from '@/lib/format';
import { paginationRange } from '@/lib/pagination';
import { userStatusColors } from '@/lib/status-colors';
import type { UserResponse } from '@/types/api';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Table, TableHeader, TableBody, TableRow, TableHead, TableCell, STICKY_END_CELL, STICKY_END_ROW } from '@/components/ui/table';
import { Card, CardAction, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Label } from '@/components/ui/label';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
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
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import {
  Download,
  Loader2,
  MoreHorizontal,
  UserPlus,
  Check,
  X,
  Edit,
  UserX,
  KeyRound,
  Trash,
  Users,
} from 'lucide-react';
import { UserCreateDialog } from './UserCreateDialog';
import { UserEditDialog } from './UserEditDialog';
import { UserDeleteDialog } from './UserDeleteDialog';
import { UserResetPasswordDialog } from './UserResetPasswordDialog';
import { cn } from '@/lib/utils';
import { DataTablePagination } from './DataTablePagination';
import { SortableColumnHeader, type SortDirection } from './SortableColumnHeader';
import { DataTableSearch } from './DataTableSearch';
import { DataTableSkeleton } from './DataTableSkeleton';
import { FilterSelect } from './FilterSelect';
import { roleLabel } from './role-label';
import { RoleSelect } from './RoleSelect';
import { ErrorState } from '@/components/layout/ErrorState';
import { EmptyState } from '@/components/layout/EmptyState';
import { useAuthStore } from '@/stores/auth-store';
import { useSettingsAdmin } from '@/hooks/use-settings-admin';
import { useAllSettings } from '@/hooks/use-settings';

const PAGE_SIZE = 20;

/** Mirrors the UserSortField allowlist on GET /admin/users/. Roles and storage
 *  are absent by design: roles is a many-to-many and storage is aggregated per
 *  page after the query, so neither can be ordered by the database. Offering a
 *  header for them would sort only the visible page, which looks correct and
 *  is not. */
const SORTABLE_FIELDS = ['username', 'email', 'status', 'last_login_at', 'created_at'] as const;
type SortField = (typeof SORTABLE_FIELDS)[number];

const DEFAULT_SORT: SortField = 'created_at';
const DEFAULT_ORDER: SortDirection = 'asc';

function parseSortField(raw: string | null): SortField {
  return SORTABLE_FIELDS.includes(raw as SortField) ? (raw as SortField) : DEFAULT_SORT;
}

function parseSortOrder(raw: string | null): SortDirection {
  return raw === 'desc' || raw === 'asc' ? raw : DEFAULT_ORDER;
}

const STATUS_OPTIONS = [
  { value: '', labelKey: 'users.filters.allUsers' },
  { value: 'pending', labelKey: 'users.filters.pending' },
  { value: 'active', labelKey: 'users.filters.active' },
  { value: 'suspended', labelKey: 'users.filters.suspended' },
  { value: 'deactivated', labelKey: 'users.filters.deactivated' },
];

const ROLE_OPTIONS = [
  { value: '', labelKey: 'users.filters.allRoles' },
  { value: 'viewer', labelKey: 'roles.viewer' },
  { value: 'editor', labelKey: 'roles.editor' },
  { value: 'admin', labelKey: 'roles.admin' },
];

const FILTER_ROLES = new Set(['viewer', 'editor', 'admin']);

function parseRoleFilter(raw: string | null): string {
  return raw && FILTER_ROLES.has(raw) ? raw : '';
}

function UserStatusBadge({ status }: Pick<UserResponse, 'status'>) {
  const { t } = useTranslation('admin');
  return (
    <Badge variant="outline" className={userStatusColors[status]}>
      {t(`users.status.${status}`)}
    </Badge>
  );
}

export function UserList() {
  const { t } = useTranslation('admin');
  const currentUserId = useAuthStore((state) => state.user?.id);
  const [page, setPage] = useState(0);
  const [statusFilter, setStatusFilter] = useState('');
  const [searchQuery, setSearchQuery] = useState('');

  const [showCreateDialog, setShowCreateDialog] = useState(false);
  const [editingUser, setEditingUser] = useState<UserResponse | null>(null);
  const [deletingUser, setDeletingUser] = useState<UserResponse | null>(null);
  const [approvingUser, setApprovingUser] = useState<UserResponse | null>(null);
  const { data: appSettings } = useAllSettings({ enabled: useSettingsAdmin() });
  const signupRole = Object.values(appSettings?.tabs ?? {})
    .flat()
    .find((s) => s.key === 'registration_default_role')?.value;
  // Null until the administrator opens the role list, so settings that load while
  // the dialog is open set the preselected role, but never replace a choice.
  const [chosenRole, setChosenRole] = useState<string | null>(null);
  const approveRole = chosenRole ?? (typeof signupRole === 'string' ? signupRole : 'viewer');
  const [rejectingUser, setRejectingUser] = useState<UserResponse | null>(null);
  const [deactivatingUser, setDeactivatingUser] = useState<UserResponse | null>(null);
  const [resettingPasswordUser, setResettingPasswordUser] = useState<UserResponse | null>(null);
  const [isExporting, setIsExporting] = useState(false);

  // Sort lives in the URL so a sorted view is shareable. Sort clicks REPLACE
  // the history entry: pushing would make five header clicks cost five Back
  // presses to leave the page, and it matches JobList's replace-on-refinement
  // pattern. The trade is that Back leaves the page instead of stepping
  // through orderings. An unrecognised ?sort= falls back to the default; the
  // API refuses it independently.
  const [searchParams, setSearchParams] = useSearchParams();
  const sortField = parseSortField(searchParams.get('sort'));
  const sortOrder = parseSortOrder(searchParams.get('order'));
  const roleFilter = parseRoleFilter(searchParams.get('role'));

  // Below xl the status sits under the username instead. A list sorted by status keeps the column, so its header shows the order.
  const statusColumnClass = sortField === 'status' ? undefined : 'max-xl:hidden';

  function handleRoleFilter(role: string) {
    const params = new URLSearchParams(searchParams);
    if (role) params.set('role', role);
    else params.delete('role');
    setSearchParams(params, { replace: true });
    setPage(0);
  }

  function handleSort(field: string) {
    // Compare against the EFFECTIVE field, not the raw param: with no ?sort=
    // the Created column already renders as the active ascending sort, so
    // clicking it must flip to descending rather than re-assert ascending.
    const next = sortField === field && sortOrder === 'asc' ? 'desc' : 'asc';
    const params = new URLSearchParams(searchParams);
    params.set('sort', field);
    params.set('order', next);
    setSearchParams(params, { replace: true });
    // A new ordering renumbers every page, so page 3 of the old sort is
    // meaningless under the new one.
    setPage(0);
  }

  const skip = page * PAGE_SIZE;
  const { data, isLoading, isFetching, error, refetch } = useUserList({
    skip,
    limit: PAGE_SIZE,
    status: statusFilter || undefined,
    role: roleFilter || undefined,
    search: searchQuery || undefined,
    sort: sortField,
    order: sortOrder,
  });

  const approveUser = useApproveUser();
  const rejectUser = useRejectUser();
  const deactivateUser = useDeactivateUser();

  function handleApprove(user: UserResponse) {
    setApprovingUser(user);
    setChosenRole(null);
  }

  function handleReject(user: UserResponse) {
    setRejectingUser(user);
  }

  function handleDeactivate(user: UserResponse) {
    setDeactivatingUser(user);
  }

  async function confirmApprove() {
    if (!approvingUser) return;
    try {
      await approveUser.mutateAsync({ userId: approvingUser.id, role: approveRole });
      setApprovingUser(null);
    } catch {
      // error stays visible via mutation state
    }
  }

  async function confirmReject() {
    if (!rejectingUser) return;
    try {
      await rejectUser.mutateAsync(rejectingUser.id);
      setRejectingUser(null);
    } catch {
      // error stays visible via mutation state
    }
  }

  async function confirmDeactivate() {
    if (!deactivatingUser) return;
    try {
      await deactivateUser.mutateAsync(deactivatingUser.id);
      setDeactivatingUser(null);
    } catch {
      // error stays visible via mutation state
    }
  }

  // A plain window.open carries no Authorization header and would get a 401,
  // so the export is fetched through the API client.
  async function handleExportCsv() {
    setIsExporting(true);
    try {
      const blob = await exportUsersCsv();
      triggerDownload(blob, datedFilename('geolens-users', 'csv'));
    } catch {
      toast.error(t('users.exportError'));
    } finally {
      setIsExporting(false);
    }
  }

  if (error) {
    return <ErrorState message={t('users.errorLoading', { message: error.message })} onRetry={() => refetch()} />;
  }

  const { totalPages, rangeStart, rangeEnd } = paginationRange(data?.total ?? 0, page, PAGE_SIZE);
  const hasFilters = statusFilter !== '' || roleFilter !== '' || searchQuery !== '';
  const isEmpty = !isLoading && data != null && data.users.length === 0;

  return (
    <>
      <Card>
        <CardHeader className="has-data-[slot=card-action]:grid-cols-1 md:has-data-[slot=card-action]:grid-cols-[1fr_auto]">
          <CardTitle
            level={2}
            className="flex items-center gap-2 text-sm font-medium"
          >
            {t('users.listHeading')}
            {data ? <Badge variant="secondary">{data.total}</Badge> : null}
          </CardTitle>
          <CardAction className="col-start-1 row-start-2 row-span-1 flex w-full flex-wrap items-center gap-2 justify-self-stretch md:col-start-2 md:row-start-1 md:row-span-2 md:w-auto md:justify-self-end">
            <DataTableSearch
              value={searchQuery}
              onChange={(v) => { setSearchQuery(v); setPage(0); }}
              placeholder={t('users.searchPlaceholder')}
            />
            <FilterSelect
              label=""
              ariaLabel={t('users.table.status')}
              value={statusFilter}
              onChange={(v) => { setStatusFilter(v); setPage(0); }}
              options={STATUS_OPTIONS.map((opt) => ({ value: opt.value, label: t(opt.labelKey) }))}
            />
            <FilterSelect
              label=""
              ariaLabel={t('users.filters.roleLabel')}
              value={roleFilter}
              onChange={handleRoleFilter}
              options={ROLE_OPTIONS.map((opt) => ({ value: opt.value, label: t(opt.labelKey) }))}
            />
            <Button
              size="sm"
              variant="outline"
              onClick={handleExportCsv}
              disabled={isExporting}
              aria-busy={isExporting || undefined}
            >
              {isExporting ? (
                <Loader2 className="me-2 h-4 w-4 animate-spin" />
              ) : (
                <Download className="me-2 h-4 w-4" />
              )}
              {t('users.exportEmailsCsv')}
            </Button>
            <Button size="sm" onClick={() => setShowCreateDialog(true)}>
              <UserPlus className="me-2 h-4 w-4" /> {t('users.addUser')}
            </Button>
          </CardAction>
        </CardHeader>
        <CardContent>
          <Table aria-label={t('users.title')}>
            <TableHeader>
              <TableRow className={STICKY_END_ROW}>
                <SortableColumnHeader
                  label={t('users.table.username')}
                  field="username"
                  activeField={sortField}
                  direction={sortOrder}
                  onSort={handleSort}
                />
                <SortableColumnHeader
                  label={t('users.table.email')}
                  field="email"
                  activeField={sortField}
                  direction={sortOrder}
                  onSort={handleSort}
                />
                {/* Roles and storage are intentionally not sortable — see
                    SORTABLE_FIELDS. */}
                <TableHead>{t('users.table.roles')}</TableHead>
                <SortableColumnHeader
                  className={statusColumnClass}
                  label={t('users.table.status')}
                  field="status"
                  activeField={sortField}
                  direction={sortOrder}
                  onSort={handleSort}
                />
                <TableHead>{t('users.table.storage')}</TableHead>
                <SortableColumnHeader
                  label={t('users.table.lastLogin')}
                  field="last_login_at"
                  activeField={sortField}
                  direction={sortOrder}
                  onSort={handleSort}
                />
                <SortableColumnHeader
                  label={t('users.table.created')}
                  field="created_at"
                  activeField={sortField}
                  direction={sortOrder}
                  onSort={handleSort}
                />
                <TableHead className={STICKY_END_CELL}>{t('users.table.actions')}</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {isLoading && !data ? (
                <DataTableSkeleton columns={[
                  { width: 'w-24' },
                  { width: 'w-32' },
                  { width: 'w-14', rounded: true },
                  { width: 'w-16', rounded: true, cellClassName: statusColumnClass },
                  { width: 'w-20' },
                  { width: 'w-20' },
                  { width: 'w-20' },
                  { width: 'w-8' },
                ]} />
              ) : isEmpty ? (
                /* Filtering to zero would render an empty table body, which
                   reads as a broken page; siblings (JobList, AuditLog,
                   SharedMaps) all say something here. */
                <TableRow>
                  <TableCell colSpan={8}>
                    <EmptyState
                      icon={Users}
                      title={hasFilters ? t('users.empty.noResults') : t('users.empty.noUsers')}
                      description={hasFilters ? t('users.empty.noResultsHint') : undefined}
                      // keepPreviousData holds the old empty page while a new query loads.
                      announce={!isFetching}
                      announceTrigger={`${searchQuery}|${statusFilter}|${roleFilter}`}
                      className="border-0 py-12"
                      action={
                        hasFilters ? (
                          <Button
                            variant="outline"
                            size="sm"
                            onClick={() => {
                              setSearchQuery('');
                              setStatusFilter('');
                              handleRoleFilter('');
                            }}
                          >
                            {t('users.empty.clearFilters')}
                          </Button>
                        ) : undefined
                      }
                    />
                  </TableCell>
                </TableRow>
              ) : (
                (data?.users ?? []).map((user) => (
                  <TableRow
                    key={user.id}
                    className={cn(STICKY_END_ROW, !user.is_active && 'text-muted-foreground')}
                  >
                    <TableCell className="font-medium">
                      {user.username}
                      {sortField !== 'status' && (
                        <div data-testid="user-status-compact" className="mt-1 xl:hidden">
                          <UserStatusBadge status={user.status} />
                        </div>
                      )}
                    </TableCell>
                    <TableCell>{user.email ?? '-'}</TableCell>
                    <TableCell>
                      <div className="flex gap-1">
                        {user.roles.map((role) => (
                          <Badge key={role} variant="secondary" className="text-xs">
                            {roleLabel(t, role)}
                          </Badge>
                        ))}
                      </div>
                    </TableCell>
                    <TableCell className={statusColumnClass}><UserStatusBadge status={user.status} /></TableCell>
                    <TableCell className="text-xs text-muted-foreground whitespace-nowrap">
                      {user.quota_usage == null ? '—' : (
                        <>
                          {formatBytes(user.quota_usage.bytes_used)}
                          {' / '}
                          {user.quota_usage.storage_cap === 0
                            ? t('common:settings.storage.unlimited')
                            : formatBytes(user.quota_usage.storage_cap)}
                        </>
                      )}
                    </TableCell>
                    <TableCell className="text-muted-foreground">
                      {user.last_login_at ? formatDate(user.last_login_at) : '—'}
                    </TableCell>
                    <TableCell>{formatDate(user.created_at)}</TableCell>
                    <TableCell className={STICKY_END_CELL}>
                      <DropdownMenu>
                        <DropdownMenuTrigger asChild>
                          <Button variant="ghost" size="sm" aria-label={t('users.actionsFor', { name: user.username })}>
                            <MoreHorizontal className="h-4 w-4" />
                          </Button>
                        </DropdownMenuTrigger>
                        <DropdownMenuContent align="end">
                          {user.status === 'pending' && (
                            <>
                              <DropdownMenuItem onClick={() => handleApprove(user)}>
                                <Check className="me-2 h-4 w-4" /> {t('users.actions.approve')}
                              </DropdownMenuItem>
                              <DropdownMenuItem onClick={() => handleReject(user)} className="text-destructive">
                                <X className="me-2 h-4 w-4" /> {t('users.actions.reject')}
                              </DropdownMenuItem>
                              <DropdownMenuSeparator />
                            </>
                          )}
                          <DropdownMenuItem onClick={() => setEditingUser(user)}>
                            <Edit className="me-2 h-4 w-4" /> {t('common:edit')}
                          </DropdownMenuItem>
                          <DropdownMenuItem
                            onClick={() => setResettingPasswordUser(user)}
                            disabled={!user.can_reset_password}
                          >
                            <KeyRound className="me-2 h-4 w-4" /> {t('users.actions.resetPassword')}
                          </DropdownMenuItem>
                          {!user.can_reset_password && (
                            <DropdownMenuLabel className="max-w-64 whitespace-normal text-xs font-normal text-foreground/75">
                              {t('users.resetPasswordDialog.unavailableForSso')}
                            </DropdownMenuLabel>
                          )}
                          {user.is_active && user.id !== currentUserId ? (
                            <DropdownMenuItem onClick={() => handleDeactivate(user)} className="text-destructive">
                              <UserX className="me-2 h-4 w-4" /> {t('users.actions.deactivate')}
                            </DropdownMenuItem>
                          ) : null}
                          {user.id !== currentUserId && (
                            <DropdownMenuItem onClick={() => setDeletingUser(user)} className="text-destructive">
                              <Trash className="me-2 h-4 w-4" /> {t('common:delete')}
                            </DropdownMenuItem>
                          )}
                        </DropdownMenuContent>
                      </DropdownMenu>
                    </TableCell>
                  </TableRow>
                ))
              )}
            </TableBody>
          </Table>

          <DataTablePagination
            page={page}
            totalPages={totalPages}
            rangeStart={rangeStart}
            rangeEnd={rangeEnd}
            total={data?.total ?? 0}
            onPageChange={setPage}
          />
        </CardContent>
      </Card>

      {/* Approve Dialog */}
      <Dialog open={!!approvingUser} onOpenChange={(open) => { if (!open) setApprovingUser(null); }}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>{t('users.approveDialog.title', { username: approvingUser?.username })}</DialogTitle>
            <DialogDescription>
              {t('users.approveDialog.description')}
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-2">
            <Label htmlFor="approve-role">{t('users.approveDialog.roleLabel')}</Label>
            <RoleSelect
              id="approve-role"
              value={approveRole}
              onChange={setChosenRole}
              onOpen={() => setChosenRole((chosen) => chosen ?? approveRole)}
            />
          </div>
          {approveUser.error && (
            <p className="text-sm text-destructive">
              {approveUser.error instanceof Error ? approveUser.error.message : t('users.approveDialog.error')}
            </p>
          )}
          <DialogFooter>
            <Button variant="outline" onClick={() => setApprovingUser(null)}>{t('common:cancel')}</Button>
            <Button onClick={confirmApprove} disabled={approveUser.isPending}>
              {approveUser.isPending ? t('users.approveDialog.approving') : t('users.approveDialog.approve')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Reject Dialog */}
      <AlertDialog open={!!rejectingUser} onOpenChange={(open) => { if (!open) setRejectingUser(null); }}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t('users.rejectDialog.title')}</AlertDialogTitle>
            <AlertDialogDescription>
              {t('users.rejectDialog.description', { username: rejectingUser?.username })}
            </AlertDialogDescription>
          </AlertDialogHeader>
          {rejectUser.error && (
            <p className="text-sm text-destructive">
              {rejectUser.error instanceof Error ? rejectUser.error.message : t('users.rejectDialog.error')}
            </p>
          )}
          <AlertDialogFooter>
            <AlertDialogCancel>{t('common:cancel')}</AlertDialogCancel>
            <AlertDialogAction
              onClick={confirmReject}
              disabled={rejectUser.isPending}
              variant="destructive"
            >
              {rejectUser.isPending ? t('users.rejectDialog.rejecting') : t('users.rejectDialog.reject')}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      {/* Deactivate Dialog */}
      <AlertDialog open={!!deactivatingUser} onOpenChange={(open) => { if (!open) setDeactivatingUser(null); }}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t('users.deactivateDialog.title')}</AlertDialogTitle>
            <AlertDialogDescription>
              {t('users.deactivateDialog.description', { username: deactivatingUser?.username })}
            </AlertDialogDescription>
          </AlertDialogHeader>
          {deactivateUser.error && (
            <p className="text-sm text-destructive">
              {deactivateUser.error instanceof Error ? deactivateUser.error.message : t('users.deactivateDialog.error')}
            </p>
          )}
          <AlertDialogFooter>
            <AlertDialogCancel>{t('common:cancel')}</AlertDialogCancel>
            <AlertDialogAction
              onClick={confirmDeactivate}
              disabled={deactivateUser.isPending}
              variant="destructive"
            >
              {deactivateUser.isPending ? t('users.deactivateDialog.deactivating') : t('users.deactivateDialog.deactivate')}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      {/* CRUD Dialogs */}
      {showCreateDialog && (
        <UserCreateDialog open onOpenChange={setShowCreateDialog} />
      )}
      {editingUser && (
        <UserEditDialog
          user={editingUser}
          open
          onOpenChange={(open) => { if (!open) setEditingUser(null); }}
        />
      )}
      {deletingUser && (
        <UserDeleteDialog
          user={deletingUser}
          open
          onOpenChange={(open) => { if (!open) setDeletingUser(null); }}
        />
      )}
      {resettingPasswordUser && (
        <UserResetPasswordDialog
          user={resettingPasswordUser}
          open
          onOpenChange={(open) => { if (!open) setResettingPasswordUser(null); }}
        />
      )}
    </>
  );
}
