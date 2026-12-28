import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import {
  useDistributions,
  useSetPrimaryDistribution,
} from '@/components/dataset/hooks/use-records';
import { useTileConfig } from '@/hooks/use-settings';
import { CopyButton } from '@/components/ui/copy-button';
import { cn } from '@/lib/utils';
import { exportFilename, isExportFormat } from '@/lib/export-formats';
import { URL_CHIP_CLASS } from '@/components/dataset/url-chip';
import { ListTotalNote } from '@/components/dataset/ListTotalNote';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Circle, CircleDot, Loader2, Download } from 'lucide-react';
import { LoadingState } from '@/components/layout/LoadingState';
import {
  getPublicApiBaseUrl,
  resolveDistributionUrl,
  isAbsoluteUrl,
  isSameOriginAbsoluteUrl,
  isFetchableDistributionUrl,
  isStorageKeyUrl,
  urlForClients,
  vectorTileUrlForClients,
} from '@/lib/dataset-access';
import { authenticatedDownload } from '@/api/datasets';
import { useCogDownload } from '@/hooks/cog-download';
import { API_BASE } from '@/lib/constants';
import type { DatasetResponse, DatasetVisibility, DistributionResponse } from '@/types/api';

interface DistributionsListProps {
  recordId: string;
  /** Owner-or-admin editor: mirrors the backend `require_permission("edit_metadata")`
   * + `_check_record_ownership` guard on the distribution PATCH endpoint.
   * Everyone else keeps the read-only view. */
  canEdit?: boolean;
  /** Names exported downloads after the dataset, e.g. `<title>.zip` for a shapefile. */
  datasetTitle?: string;
  /** The dataset's own vector tile URL is listed with an API key placeholder unless it is public and published. */
  visibility?: DatasetVisibility;
  recordStatus?: DatasetResponse['record_status'];
  /** The raster whose COG download route stands in for a stored file's key. Without it that row is left out. */
  cogDatasetId?: string;
}

const TYPE_ORDER = ['download', 'api', 'tiles', 'other'] as const;
type DistributionGroup = (typeof TYPE_ORDER)[number];

const TYPE_LABEL_KEYS: Record<DistributionGroup, string> = {
  download: 'distributions.download',
  api: 'distributions.api',
  tiles: 'distributions.tiles',
  other: 'distributions.other',
};

const DISTRIBUTION_GROUPS: Record<string, DistributionGroup> = {
  download: 'download',
  api: 'api',
  ogcService: 'api',
  ogc_features: 'api',
  vector_tiles: 'tiles',
  tiles: 'tiles',
  webApp: 'other',
  offlineAccess: 'other',
  other: 'other',
};

/** Saved name for a row's download: the dataset title for a generated export, the row's own name otherwise. */
function distributionFilename(distribution: DistributionResponse, datasetTitle?: string): string {
  if (
    datasetTitle &&
    distribution.auto_generated &&
    distribution.distribution_type === 'download' &&
    isExportFormat(distribution.format)
  ) {
    return exportFilename(datasetTitle, distribution.format);
  }
  const base = (distribution.title?.trim() || distribution.distribution_type).replace(/[/\\]/g, '_');
  return `${base}.${distribution.format}`;
}

/** The server names generated downloads in English ("KML Download"); show them in the UI language. Names a person typed stay as written. */
function distributionDisplayTitle(
  distribution: DistributionResponse,
  t: (key: string, options: Record<string, unknown>) => string,
): string {
  if (
    distribution.auto_generated &&
    distribution.distribution_type === 'download' &&
    isExportFormat(distribution.format)
  ) {
    return t('distributions.downloadTitle', { format: t(`export.${distribution.format}`, {}) });
  }
  return distribution.title ?? '';
}

/** The row's title without a leading or trailing "Download" word, so "GeoParquet Download" reads "Download GeoParquet" in a button name. */
export function distributionShortName(distribution: DistributionResponse): string {
  const stripped = (distribution.title ?? '')
    .replace(/^\s*download\b[\s:-]*/i, '')
    .replace(/[\s:-]*\bdownload\s*$/i, '')
    .trim();
  return stripped || distribution.format || distribution.distribution_type;
}

/**
 * Button names for rows in render order: the short name, plus the format where names
 * collide, then a 1..k position within any set that still collides.
 */
function buttonNames(
  ordered: DistributionResponse[],
  t: (key: string, options: Record<string, unknown>) => string,
): Map<string, string> {
  const shorts = ordered.map(distributionShortName);
  const withFormat = ordered.map((d, i) =>
    shorts.filter((n) => n === shorts[i]).length > 1
      ? t('distributions.nameWithFormat', { name: shorts[i], format: d.format || d.distribution_type })
      : shorts[i],
  );
  const seen = new Map<string, number>();
  return new Map(
    ordered.map((d, i) => {
      const name = withFormat[i];
      if (withFormat.filter((n) => n === name).length === 1) return [d.id, name];
      const position = (seen.get(name) ?? 0) + 1;
      seen.set(name, position);
      return [d.id, t('distributions.nameWithPosition', { name, position })];
    }),
  );
}

function shapefileNoticeId(distribution: DistributionResponse) {
  return distribution.auto_generated && distribution.distribution_type === 'download' && distribution.format === 'shp'
    ? `shp-limits-${distribution.id}`
    : undefined;
}

function CopyableUrl({
  name,
  distribution,
  publicApiUrl,
  datasetTitle,
  cogDatasetId,
  copyValue,
  className,
}: {
  /** Names this row's buttons for assistive technology. */
  name: string;
  distribution: DistributionResponse;
  datasetTitle?: string;
  /** Set on the row that downloads this raster's COG. */
  cogDatasetId?: string;
  /** What the copy button gives, when it differs from the address shown and downloaded. */
  copyValue?: string;
  publicApiUrl: string | null | undefined;
  className?: string;
}) {
  const { t } = useTranslation('dataset');
  const downloadCog = useCogDownload();
  const [downloading, setDownloading] = useState(false);
  const downloadLabel = t('distributions.downloadNamed', { name });
  const resolvedUrl = resolveDistributionUrl(distribution.url, publicApiUrl);
  // Same-origin (relative, or absolute matching this
  // instance's own API) gets the bearer token; a genuinely external url
  // (e.g. a manual viewer-app link) must never receive it.
  const isSameOriginApiResource =
    !isAbsoluteUrl(distribution.url) || isSameOriginAbsoluteUrl(distribution.url);
  // A vector-tile row's url is a template (/tiles/data.<table>/{z}/{x}/{y}.pbf,
  // no literal resource at that path). It doesn't resolve with a single fetch,
  // so ONLY an actually-fetchable url gets a download action.
  const isFetchable = isFetchableDistributionUrl(distribution.url);
  // One of this instance's own API rows (an OGC endpoint) answers with one page
  // of items, so a save button would not deliver the dataset.
  const isOwnApiEndpoint =
    isSameOriginApiResource && getDistributionGroup(distribution.distribution_type) === 'api';

  // A plain <a href download> navigation carries no Authorization header, so a
  // private or unpublished dataset's export endpoint rejects it as anonymous.
  // Route same-origin GeoLens resources through a refresh-aware, authenticated
  // fetch-and-save flow (api/datasets.ts's authenticatedDownload).
  async function handleAuthenticatedDownload() {
    if (downloading) return;
    setDownloading(true);
    try {
      if (cogDatasetId) {
        await downloadCog(cogDatasetId);
        return;
      }
      // A relative url is fetched through this app's own API base: the public
      // API URL can name another origin (a different host, or a dev server),
      // which would make the fetch cross-origin.
      const target = isAbsoluteUrl(distribution.url)
        ? resolvedUrl
        : `${API_BASE}${distribution.url}`;
      await authenticatedDownload(target, distributionFilename(distribution, datasetTitle));
    } catch (err) {
      toast.error(
        err instanceof Error
          ? err.message
          : t('distributions.downloadFailed', { defaultValue: 'Failed to download.' }),
      );
    } finally {
      setDownloading(false);
    }
  }

  return (
    <div className={cn('flex min-w-0 items-center gap-2', className)}>
      <code className={URL_CHIP_CLASS} title={resolvedUrl}>
        {resolvedUrl}
      </code>
      {/* Copy alone cannot fetch the resource. Same-origin GeoLens
          resources download through the authenticated fetch flow (needed for
          private/unpublished datasets); an external URL from a manual
          distribution is a plain link instead — it is not ours to attach a
          bearer token to. A tile-template row (see isFetchable above) gets no
          download action at all, and neither does one of this instance's own
          API rows: copy remains the only way to get the value, since a single
          fetch would not return the dataset. */}
      {isFetchable &&
        !isOwnApiEndpoint &&
        (isSameOriginApiResource ? (
          <Button
            variant="ghost"
            size="icon"
            className="h-7 w-7 shrink-0"
            onClick={handleAuthenticatedDownload}
            disabled={downloading}
            aria-label={downloadLabel}
            aria-describedby={shapefileNoticeId(distribution)}
            title={downloadLabel}
          >
            {downloading ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
            ) : (
              <Download className="h-3.5 w-3.5" />
            )}
          </Button>
        ) : (
          <Button variant="ghost" size="icon" className="h-7 w-7 shrink-0" asChild>
            <a
              href={resolvedUrl}
              target="_blank"
              rel="noopener noreferrer"
              aria-label={downloadLabel}
              aria-describedby={shapefileNoticeId(distribution)}
              title={downloadLabel}
            >
              <Download className="h-3.5 w-3.5" />
            </a>
          </Button>
        ))}
      <CopyButton value={copyValue ?? resolvedUrl} label={t('distributions.copyNamedUrl', { name })} />
    </div>
  );
}

/** Title alone can collide: `uq_record_distribution` covers (record_id,
 * distribution_type, format, url), not title, so two manual rows can share one,
 * and a truncated URL is only unique up to the truncation. The row's own `id`
 * is the one field the database guarantees unique; use it untruncated. */
function distributionLabel(distribution: DistributionResponse): string {
  const base =
    distribution.title?.trim() || distribution.format || distribution.distribution_type;
  return `${base} (${distribution.id})`;
}

/** Radio-style set-primary control. Rendered only for manual (non-auto_generated)
 * rows: `update_distribution` rejects any write, `is_primary` included, against
 * an auto_generated row with a 400. The currently primary manual row renders
 * checked and disabled; clicking another PATCHes it to `is_primary: true`,
 * which the backend applies as a last-write-wins demote of every other row.
 *
 * `isMutating` disables every sibling control while any promotion is in flight,
 * not just the clicked one: a second click would fire a concurrent PATCH, and
 * since both transactions demote-then-promote against
 * `uq_record_distribution_primary`, the winner is transaction order, not click
 * order. `isPendingThisRow` only decides which button shows the spinner. The
 * accessible name (`distributionLabel`) identifies the row so a screen reader
 * can tell two "Set as primary" buttons apart. */
function SetPrimaryControl({
  distribution,
  onSelect,
  isMutating,
  isPendingThisRow,
}: {
  distribution: DistributionResponse;
  onSelect: (distributionId: string) => void;
  isMutating: boolean;
  isPendingThisRow: boolean;
}) {
  const { t } = useTranslation('dataset');
  const name = distributionLabel(distribution);
  const label = distribution.is_primary
    ? t('distributions.currentPrimary', { name })
    : t('distributions.setPrimary', { name });

  return (
    <Button
      variant="ghost"
      size="icon-xs"
      onClick={() => onSelect(distribution.id)}
      disabled={distribution.is_primary || isMutating}
      aria-label={label}
      title={label}
    >
      {isPendingThisRow ? (
        <Loader2 className="h-3 w-3 animate-spin" />
      ) : distribution.is_primary ? (
        <CircleDot className="h-3 w-3" />
      ) : (
        <Circle className="h-3 w-3" />
      )}
    </Button>
  );
}

export function getDistributionGroup(distributionType: string): DistributionGroup {
  return DISTRIBUTION_GROUPS[distributionType] ?? 'other';
}

function groupByType(
  distributions: DistributionResponse[],
): Map<DistributionGroup, DistributionResponse[]> {
  const groups = new Map<DistributionGroup, DistributionResponse[]>();
  for (const dist of distributions) {
    const type = getDistributionGroup(dist.distribution_type);
    const existing = groups.get(type) ?? [];
    existing.push(dist);
    groups.set(type, existing);
  }
  return groups;
}

export function DistributionsList({ recordId, canEdit = false, visibility = 'public', datasetTitle, cogDatasetId, recordStatus }: DistributionsListProps) {
  const { t } = useTranslation('dataset');
  const { data, isLoading, error } = useDistributions(recordId);
  const { data: tileConfig } = useTileConfig();
  const publicApiBaseUrl = getPublicApiBaseUrl(tileConfig);
  const setPrimary = useSetPrimaryDistribution(recordId);

  if (isLoading) {
    return <LoadingState className="py-6" />;
  }

  if (error) {
    return (
      <p className="text-sm text-destructive py-4 text-center">
        {t('distributions.loadError', { defaultValue: 'Failed to load distributions.' })}
      </p>
    );
  }

  const cogRowIds = new Set<string>();
  const distributions = (data?.distributions ?? []).flatMap((d) => {
    if (isStorageKeyUrl(d.url)) {
      if (!cogDatasetId) return [];
      cogRowIds.add(d.id);
      return [{ ...d, url: `/datasets/${cogDatasetId}/download/cog` }];
    }
    return d.distribution_type === 'vector_tiles'
      ? [{ ...d, url: vectorTileUrlForClients(d.url, visibility, publicApiBaseUrl, recordStatus) }]
      : [d];
  });

  if (distributions.length === 0) {
    return (
      <p className="text-sm text-muted-foreground py-4 text-center">
        {t('distributions.noDistributions')}
      </p>
    );
  }

  const grouped = groupByType(distributions);
  const names = buttonNames(
    TYPE_ORDER.flatMap((type) => grouped.get(type) ?? []),
    t,
  );

  const parquet = grouped.get('download')?.find((dist) => dist.format === 'parquet');

  return (
    <div className="space-y-5">
      {TYPE_ORDER.filter((type) => grouped.has(type)).map((type) => (
        <section key={type} aria-labelledby={`distributions-${type}`}>
          <h3 id={`distributions-${type}`} className="mb-1 text-sm font-medium">
            {t(TYPE_LABEL_KEYS[type])}
          </h3>
          <ul className="divide-y">
            {grouped.get(type)!.map((dist) => (
              <li key={dist.id} className="py-2">
                <div className="flex flex-wrap items-center gap-x-2 gap-y-1.5">
                  <Badge variant="outline" className="text-xs">
                    {dist.format}
                  </Badge>
                  {(dist.title || cogRowIds.has(dist.id)) && (
                    <span className="text-sm font-medium">
                      {dist.title ? distributionDisplayTitle(dist, t) : t('distributions.downloadTitle', { format: 'COG' })}
                    </span>
                  )}
                  {dist.is_primary && (
                    <Badge variant="secondary" className="text-xs">
                      {t('distributions.primary')}
                    </Badge>
                  )}
                  {canEdit && !dist.auto_generated && (
                    <SetPrimaryControl
                      distribution={dist}
                      onSelect={(distributionId) => setPrimary.mutate(distributionId)}
                      isMutating={setPrimary.isPending}
                      isPendingThisRow={setPrimary.isPending && setPrimary.variables === dist.id}
                    />
                  )}
                  <CopyableUrl
                    name={names.get(dist.id) ?? dist.id}
                    distribution={dist}
                    publicApiUrl={publicApiBaseUrl}
                    datasetTitle={datasetTitle}
                    cogDatasetId={cogRowIds.has(dist.id) ? cogDatasetId : undefined}
                    copyValue={cogRowIds.has(dist.id)
                      ? urlForClients(resolveDistributionUrl(dist.url, publicApiBaseUrl), visibility, recordStatus)
                      : undefined}
                    className="min-w-56 flex-1 basis-56"
                  />
                </div>
                {shapefileNoticeId(dist) && (
                  <p id={shapefileNoticeId(dist)} className="mt-1 text-xs text-muted-foreground">
                    {t('export.shpLimits')}
                  </p>
                )}
                {dist.description && (
                  <p className="mt-1 text-xs text-muted-foreground">{dist.description}</p>
                )}
              </li>
            ))}
          </ul>
        </section>
      ))}
      <ListTotalNote shown={data?.distributions.length ?? 0} total={data?.total} />
      {parquet && <DuckDbHint distribution={parquet} datasetTitle={datasetTitle} />}
    </div>
  );
}

/** GeoParquet is lakehouse-native: a copy-paste DuckDB snippet makes the download queryable, not just archived. */
function DuckDbHint({
  distribution,
  datasetTitle,
}: {
  distribution: DistributionResponse;
  datasetTitle?: string;
}) {
  const { t } = useTranslation('dataset');
  const saved = distributionFilename(distribution, datasetTitle);
  // A single quote must be doubled to stay a valid DuckDB string literal. A
  // control character could act on the terminal the snippet is pasted into.
  const file = saved.replace(/\p{Cc}/gu, '').replace(/'/g, "''");
  const snippet = `INSTALL spatial; LOAD spatial;\nSELECT * FROM '${file}' LIMIT 10;`;

  return (
    <div className="rounded-md border bg-muted/30 p-2.5">
      <div className="mb-1.5 flex items-center justify-between">
        <span className="font-mono text-2xs uppercase tracking-wide text-muted-foreground">
          {t('export.duckdbHint', { defaultValue: 'Query with DuckDB' })}
        </span>
        <CopyButton value={snippet} />
      </div>
      <pre
        className="overflow-x-auto rounded-sm text-2xs leading-5 text-foreground outline-none focus-visible:ring-2 focus-visible:ring-ring"
        role="region"
        aria-label={t('export.duckdbHint', { defaultValue: 'Query with DuckDB' })}
        tabIndex={0} // eslint-disable-line jsx-a11y/no-noninteractive-tabindex -- scrollable region must be keyboard-focusable when it overflows
      >
        <code>{snippet}</code>
      </pre>
    </div>
  );
}
