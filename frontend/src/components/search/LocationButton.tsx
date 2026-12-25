import { useTranslation } from 'react-i18next';
import { MapPin } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { useSearchStore } from '@/stores/search-store';

interface LocationButtonProps {
  onClick: () => void;
  compact?: boolean;
  className?: string;
}

/** Opens the container's area picker. */
export function LocationButton({ onClick, compact = false, className }: LocationButtonProps) {
  const { t } = useTranslation('search');
  const bbox = useSearchStore((s) => s.bbox);
  return (
    <Button
      type="button"
      variant="outline"
      size={compact ? 'sm' : 'default'}
      className={className}
      onClick={onClick}
    >
      <MapPin className={compact ? 'me-1 size-3.5' : 'size-4'} />
      {bbox
        ? t('filters.updateLocation', { defaultValue: 'Update location area' })
        : t('filters.location')}
    </Button>
  );
}
