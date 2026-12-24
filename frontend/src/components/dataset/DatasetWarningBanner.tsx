import { AlertTriangle } from 'lucide-react';

interface DatasetWarningBannerProps {
  title: string;
  description: string;
  className?: string;
}

/** A warning about the dataset's current state, shown above its page content. */
export function DatasetWarningBanner({ title, description, className }: DatasetWarningBannerProps) {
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
          <p className="font-semibold">{title}</p>
          <p className="text-xs text-muted-foreground">{description}</p>
        </div>
      </div>
    </div>
  );
}
