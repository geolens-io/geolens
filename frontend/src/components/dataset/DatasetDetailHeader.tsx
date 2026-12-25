import { Fragment } from 'react';
import type { ComponentProps, ComponentType } from 'react';
import { Link } from 'react-router';
import { useTranslation } from 'react-i18next';
import { MoreHorizontal } from 'lucide-react';
import { InlineEdit } from '@/components/dataset/InlineEdit';
import { Button } from '@/components/ui/button';
import {
  Breadcrumb,
  BreadcrumbItem,
  BreadcrumbLink,
  BreadcrumbList,
  BreadcrumbPage,
  BreadcrumbSeparator,
} from '@/components/ui/breadcrumb';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import { useIsMobile } from '@/hooks/use-mobile';
import { cn } from '@/lib/utils';

type ActionVariant = Exclude<ComponentProps<typeof Button>['variant'], null | undefined>;

export interface DatasetDetailHeaderAction {
  id: string;
  label: string;
  icon: ComponentType<{ className?: string }>;
  onSelect: () => void;
  priority: number;
  visible: boolean;
  disabled?: boolean;
  /** Why a disabled action is unavailable. Given, the action stays focusable
   * and inert, shows the reason, and takes it as its accessible description. */
  disabledReason?: string;
  variant?: ActionVariant;
  /** HTML tooltip string surfaced on the overflow DropdownMenuItem title attribute.
   * Allows audit-style DOM snapshots to discover the action without expanding the menu. */
  tooltip?: string;
}

interface DatasetDetailHeaderBreadcrumb {
  label: string;
  to: string;
}

interface DatasetDetailHeaderProps {
  title: string;
  onTitleSave?: (newTitle: string) => Promise<void>;
  onTitleEditStart?: () => void;
  onTitleConflictChange?: (open: boolean) => void;
  canEditTitle?: boolean;
  actions?: DatasetDetailHeaderAction[];
  breadcrumbs?: DatasetDetailHeaderBreadcrumb[];
  leadingContent?: React.ReactNode;
  /** Apart from the actions: at the far end of their row, or under them when
   * they sit beside the title. */
  trailingContent?: React.ReactNode;
  statsLine?: React.ReactNode;
  className?: string;
}

function disabledReasonId(action: DatasetDetailHeaderAction): string | undefined {
  return action.disabled && action.disabledReason
    ? `dataset-header-action-${action.id}-reason`
    : undefined;
}

const DESKTOP_PRIMARY_ACTION_LIMIT = 1;
const MOBILE_PRIMARY_ACTION_LIMIT = 0;

export function partitionActions(actions: DatasetDetailHeaderAction[], isMobile: boolean) {
  const visibleActions = actions
    .map((action, index) => ({ action, index }))
    .filter(({ action }) => action.visible)
    .sort((a, b) => {
      if (a.action.priority !== b.action.priority) {
        return a.action.priority - b.action.priority;
      }
      return a.index - b.index;
    })
    .map(({ action }) => action);

  const primaryLimit = isMobile ? MOBILE_PRIMARY_ACTION_LIMIT : DESKTOP_PRIMARY_ACTION_LIMIT;
  return {
    primary: visibleActions.slice(0, primaryLimit),
    overflow: visibleActions.slice(primaryLimit),
  };
}

export function DatasetDetailHeader({
  title,
  onTitleSave,
  onTitleEditStart,
  onTitleConflictChange,
  canEditTitle = false,
  actions = [],
  breadcrumbs,
  leadingContent,
  trailingContent,
  statsLine,
  className,
}: DatasetDetailHeaderProps) {
  const { t } = useTranslation('dataset');
  const isMobile = useIsMobile();
  const { primary, overflow } = partitionActions(actions, isMobile);
  const isTitleEditable = canEditTitle && Boolean(onTitleSave);

  return (
    <div className={cn('@container space-y-3', className)}>
      {breadcrumbs && breadcrumbs.length > 0 && (
        <Breadcrumb>
          <BreadcrumbList>
            {breadcrumbs.map((crumb, index) => (
              <Fragment key={crumb.to}>
                {index > 0 && <BreadcrumbSeparator />}
                <BreadcrumbItem>
                  <BreadcrumbLink asChild>
                    <Link to={crumb.to}>{crumb.label}</Link>
                  </BreadcrumbLink>
                </BreadcrumbItem>
              </Fragment>
            ))}
            <BreadcrumbSeparator />
            <BreadcrumbItem>
              <BreadcrumbPage>{title}</BreadcrumbPage>
            </BreadcrumbItem>
          </BreadcrumbList>
        </Breadcrumb>
      )}

      <div className="flex flex-col @5xl:flex-row @5xl:items-start @5xl:justify-between gap-2 @5xl:gap-4">
        <div className="min-w-0 @5xl:flex-1">
          <h1 className="text-2xl md:text-3xl font-semibold tracking-tight break-words">
            {isTitleEditable ? (
              <InlineEdit
                value={title}
                onSave={onTitleSave!}
                onEditStart={onTitleEditStart}
                onConflictChange={onTitleConflictChange}
                as="span"
                canEdit
                className="inline"
                placeholder={t('header.titleFieldLabel')}
              />
            ) : (
              title
            )}
          </h1>
          {statsLine && (
            <div className="mt-1 flex items-center gap-1.5 text-sm text-muted-foreground flex-wrap">
              {statsLine}
            </div>
          )}
        </div>

        {(leadingContent || trailingContent || primary.length > 0 || overflow.length > 0) && (
          // Beside the title, the trailing content drops under the actions so it
          // takes no width from the title.
          <div className="flex items-center gap-2 flex-wrap @5xl:flex-col @5xl:flex-nowrap @5xl:items-end @5xl:shrink-0">
            <div className="contents @5xl:flex @5xl:items-center @5xl:gap-2">
              {leadingContent}
              {primary.map((action) => {
                const reasonId = disabledReasonId(action);
                return (
                  <Fragment key={action.id}>
                    <Button
                      variant={action.variant ?? 'outline'}
                      size="sm"
                      onClick={reasonId ? undefined : action.onSelect}
                      disabled={action.disabled && !reasonId}
                      aria-disabled={reasonId ? true : undefined}
                      aria-describedby={reasonId}
                      className="aria-disabled:cursor-not-allowed aria-disabled:opacity-50"
                      data-testid={`dataset-header-action-${action.id}`}
                    >
                      <action.icon className="h-4 w-4" />
                      {action.label}
                    </Button>
                    {reasonId && (
                      <span aria-hidden="true" className="max-w-64 text-xs text-muted-foreground">
                        {action.disabledReason}
                      </span>
                    )}
                  </Fragment>
                );
              })}
              {/* The descriptions live outside the menu, whose children may only
                  be items, and are always in the document. */}
              {[...primary, ...overflow].map((action) => {
                const reasonId = disabledReasonId(action);
                return reasonId ? (
                  <span key={reasonId} id={reasonId} className="sr-only">
                    {action.disabledReason}
                  </span>
                ) : null;
              })}

              {overflow.length > 0 && (
                <DropdownMenu>
                  <DropdownMenuTrigger asChild>
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      aria-label={t('header.moreActions', { defaultValue: 'More actions' })}
                      data-testid="dataset-header-overflow-trigger"
                    >
                      <MoreHorizontal className="h-4 w-4" />
                      <span className="hidden sm:inline">
                        {t('header.more', { defaultValue: 'More' })}
                      </span>
                    </Button>
                  </DropdownMenuTrigger>
                  <DropdownMenuContent align="end">
                    {overflow.map((action) => {
                      const reasonId = disabledReasonId(action);
                      return (
                        <DropdownMenuItem
                          key={action.id}
                          disabled={action.disabled && !reasonId}
                          aria-disabled={reasonId ? true : undefined}
                          onSelect={reasonId ? (event) => event.preventDefault() : action.onSelect}
                          aria-describedby={reasonId}
                          textValue={action.label}
                          className="flex-wrap aria-disabled:cursor-not-allowed aria-disabled:text-muted-foreground"
                          data-testid={`dataset-header-overflow-${action.id}`}
                          title={action.tooltip}
                        >
                          <action.icon className="h-4 w-4" />
                          {action.label}
                          {/* Hidden here so it stays out of the item's name; the
                              description reads the copy outside the menu. */}
                          {reasonId && (
                            <span
                              aria-hidden="true"
                              className="basis-full max-w-64 text-xs text-muted-foreground"
                            >
                              {action.disabledReason}
                            </span>
                          )}
                        </DropdownMenuItem>
                      );
                    })}
                  </DropdownMenuContent>
                </DropdownMenu>
              )}
            </div>
            {trailingContent && <div className="ms-auto">{trailingContent}</div>}
          </div>
        )}
      </div>
    </div>
  );
}
