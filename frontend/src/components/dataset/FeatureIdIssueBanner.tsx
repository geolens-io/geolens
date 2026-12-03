import { AlertTriangle } from 'lucide-react';
import { useTranslation } from 'react-i18next';

const COPY = {
  feature_ids_repeat: {
    title: 'featureIds.repeatTitle',
    description: 'featureIds.repeatDescription',
  },
  feature_ids_unverified: {
    title: 'featureIds.unverifiedTitle',
    description: 'featureIds.unverifiedDescription',
  },
} as const;

interface FeatureIdIssueBannerProps {
  issue: string | null | undefined;
  className?: string;
}

/** Warns that a dataset's view repeats a gid, or could not be checked, so a read by feature id can return the wrong row. */
export function FeatureIdIssueBanner({ issue, className }: FeatureIdIssueBannerProps) {
  const { t } = useTranslation('dataset');
  const copy = issue ? COPY[issue as keyof typeof COPY] : undefined;
  if (!copy) return null;

  return (
    <div
      role="status"
      className={[
        'rounded-md border border-warning/30 bg-warning/10 p-3 text-sm text-foreground',
        className ?? '',
      ]
        .join(' ')
        .trim()}
    >
      <div className="flex items-start gap-2">
        <AlertTriangle className="mt-0.5 size-4 shrink-0 text-warning" aria-hidden="true" />
        <div className="space-y-1">
          <p className="font-semibold">{t(copy.title)}</p>
          <p className="text-xs text-muted-foreground">{t(copy.description)}</p>
        </div>
      </div>
    </div>
  );
}
