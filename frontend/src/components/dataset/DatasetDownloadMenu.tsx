import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import { Download } from 'lucide-react';
import { Button } from '@/components/ui/button';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import { downloadExport } from '@/api/datasets';
import { exportFormatsFor, exportFilename, type ExportFormat } from '@/lib/export-formats';

interface DatasetDownloadMenuProps {
  datasetId: string;
  datasetName: string;
  /** Null for a dataset without a geometry column, which exports CSV only. */
  geometryType?: string | null;
}

export function DatasetDownloadMenu({ datasetId, datasetName, geometryType }: DatasetDownloadMenuProps) {
  const { t } = useTranslation('dataset');

  const active = useRef<AbortController | null>(null);
  const [pending, setPending] = useState(false);

  useEffect(() => () => active.current?.abort(), [datasetId]);

  const handleSelect = async (format: ExportFormat) => {
    if (active.current) return;
    const controller = new AbortController();
    active.current = controller;
    setPending(true);
    try {
      await downloadExport(datasetId, format, exportFilename(datasetName, format), controller.signal);
    } catch (err) {
      if (controller.signal.aborted || (err instanceof DOMException && err.name === 'AbortError')) return;
      toast.error(err instanceof Error && !(err instanceof DOMException) && err.message ? err.message : t('export.failed'));
    } finally {
      active.current = null;
      setPending(false);
    }
  };

  return (
    <>
      <DropdownMenu>
        <DropdownMenuTrigger asChild disabled={pending}>
          <Button type="button" variant="outline" size="sm" data-testid="dataset-header-download">
            <Download className="h-4 w-4" />
            {pending ? t('export.downloading') : t('actions.download')}
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end">
          {exportFormatsFor(geometryType).map((f) => (
            <DropdownMenuItem
              key={f.value}
              onSelect={() => void handleSelect(f.value)}
            >
              {t(f.labelKey)}
            </DropdownMenuItem>
          ))}
        </DropdownMenuContent>
      </DropdownMenu>
      <span role="status" className="sr-only">{pending && t('export.downloading')}</span>
      {pending && (
        <Button type="button" variant="outline" size="sm" onClick={() => active.current?.abort()}>
          {t('export.cancelDownload')}
        </Button>
      )}
    </>
  );
}
