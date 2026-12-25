import { useTranslation } from 'react-i18next';
import { Loader2 } from 'lucide-react';
import { toast } from 'sonner';
import type { DatasetResponse } from '@/types/api';
import { Card, CardAction, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { qualityScoreClasses, semanticBadgeColors } from '@/lib/status-colors';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { useRecomputeQuality } from '@/components/dataset/hooks/use-dataset';
import { formatMutationError } from '@/lib/error-map';
import { deriveQualityFreshness } from '@/lib/quality-freshness';

type QualityScore = NonNullable<DatasetResponse['quality_detail']>;

interface QualityScoreCardProps {
  datasetId: string;
  qualityScore: QualityScore | null | undefined;
  updateFrequency?: DatasetResponse['update_frequency'];
  canEdit?: boolean;
}

const dimensions: { key: keyof QualityScore; labelKey: string; weight: number }[] = [
  { key: 'metadata_completeness', labelKey: 'quality.metadataCompleteness', weight: 30 },
  { key: 'geometry_validity', labelKey: 'quality.geometryValidity', weight: 30 },
  { key: 'attribute_completeness', labelKey: 'quality.attributeCompleteness', weight: 25 },
  { key: 'crs_defined', labelKey: 'quality.crsDefined', weight: 15 },
];

function barColor(score: number): string {
  if (score >= 80) return 'bg-success';
  if (score >= 60) return 'bg-warning';
  return 'bg-destructive';
}

function freshnessBadgeClass(state: 'fresh' | 'stale' | 'missing'): string {
  if (state === 'fresh') return semanticBadgeColors.success;
  if (state === 'stale') return semanticBadgeColors.warning;
  return 'bg-muted text-muted-foreground border-border';
}

function RecomputeButton({ datasetId }: { datasetId: string }) {
  const { t } = useTranslation('dataset');
  const recompute = useRecomputeQuality(datasetId);
  return (
    <Button
      type="button"
      variant="outline"
      size="sm"
      disabled={recompute.isPending}
      onClick={() => recompute.mutate(undefined, {
        onSuccess: () => toast.success(t('quality.recomputed')),
        onError: (err) => toast.error(formatMutationError('dataset:quality.recomputeFailed', err)),
      })}
    >
      {recompute.isPending && <Loader2 className="size-4 animate-spin" />}
      {recompute.isPending ? t('quality.recomputing') : t('quality.recompute')}
    </Button>
  );
}

export function QualityScoreCard({ datasetId, qualityScore, updateFrequency, canEdit = false }: QualityScoreCardProps) {
  const { t, i18n } = useTranslation('dataset');
  if (!qualityScore) return null;

  const freshness = deriveQualityFreshness({
    computedAt: qualityScore.computed_at,
    updateFrequency,
    locale: i18n.language,
  });
  const cadenceGuidance = t(
    freshness.cadence === 'unknown'
      ? 'quality.freshness.cadenceUnknown'
      : `quality.freshness.cadence${freshness.cadence.charAt(0).toUpperCase()}${freshness.cadence.slice(1)}`,
  );
  const freshnessBadgeLabel = t(`quality.freshness.state.${freshness.state}`);
  const remediationHint = t(canEdit
    ? `quality.freshness.remediation.${freshness.state}`
    : 'quality.freshness.readOnlyGuidance');
  const absoluteTimestamp = freshness.absoluteTimestamp ?? t('quality.freshness.notAvailable');
  const relativeAge = freshness.relativeAge ?? t('quality.freshness.unknownAge');
  const activeWeight = dimensions.reduce(
    (sum, { key, weight }) => sum + (qualityScore[key] == null ? 0 : weight),
    0,
  );

  return (
    <Card>
      <CardHeader className="gap-3">
        <div className="space-y-1">
          <CardTitle level={2}>{t('quality.title')}</CardTitle>
          <p className="text-xs text-muted-foreground" data-testid="quality-freshness-time">
            {t('quality.assessedAt', { date: absoluteTimestamp, age: relativeAge })}
          </p>
        </div>
        <CardAction className="flex items-center gap-2">
          {canEdit && <RecomputeButton datasetId={datasetId} />}
          <Badge className={qualityScoreClasses(qualityScore.overall)}>
            {Math.round(qualityScore.overall)}
          </Badge>
        </CardAction>

        <div className="col-span-full flex flex-wrap items-center gap-2">
          <Badge
            className={freshnessBadgeClass(freshness.state)}
            data-testid="quality-freshness-badge"
          >
            {freshnessBadgeLabel}
          </Badge>
          <p className="text-xs text-muted-foreground" data-testid="quality-cadence-guidance">
            {cadenceGuidance}
          </p>
        </div>

        {(freshness.state === 'stale' || freshness.state === 'missing') && (
          <p className="col-span-full text-xs text-warning" data-testid="quality-remediation-hint">
            {remediationHint}
          </p>
        )}
        <p className="col-span-full text-xs text-muted-foreground">
          {t('quality.assessmentVsSource')}
        </p>
      </CardHeader>
      <CardContent className="space-y-3">
        <p className="text-xs text-muted-foreground">{t('quality.scoreExplanation')}</p>
        {dimensions.map(({ key, labelKey, weight }) => {
          type NumericScoreKey = Exclude<keyof QualityScore, 'computed_at' | 'overall'>;
          const raw = qualityScore[key as NumericScoreKey];
          const value = raw ?? 0;
          return (
            <div key={key} className="space-y-1">
              <div className="flex items-center justify-between text-xs text-muted-foreground">
                <span>{t(labelKey)}</span>
                <span>{raw != null ? `${Math.round(value)} (${Math.round(weight / activeWeight * 100)}%)` : '—'}</span>
              </div>
              <div className="h-2 rounded-full bg-muted">
                <div
                  className={`h-2 rounded-full transition-[width] duration-300 ease-out ${barColor(value)}`}
                  style={{ width: `${Math.min(value, 100)}%` }}
                />
              </div>
            </div>
          );
        })}
        <p className="text-xs text-muted-foreground">{t('quality.metadataExplanation')}</p>
      </CardContent>
    </Card>
  );
}
