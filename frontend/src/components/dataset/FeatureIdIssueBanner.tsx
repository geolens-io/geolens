import { useTranslation } from 'react-i18next';
import { DatasetWarningBanner } from '@/components/dataset/DatasetWarningBanner';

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
    <DatasetWarningBanner
      title={t(copy.title)}
      description={t(copy.description)}
      className={className}
    />
  );
}
