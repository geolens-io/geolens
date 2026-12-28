import { Fragment, useEffect, useId, useRef, useState } from 'react';
import { flushSync } from 'react-dom';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import { Download } from 'lucide-react';
import { Button } from '@/components/ui/button';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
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

  const shpLimitsId = useId();
  const active = useRef<AbortController | null>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const restoreFocus = useRef(false);
  const [phase, setPhase] = useState<'idle' | 'downloading' | 'committing'>('idle');
  const pending = phase !== 'idle';
  const status = phase === 'committing' ? t('export.savingFile') : t('export.downloading');

  useEffect(() => () => {
    restoreFocus.current = false;
    active.current?.abort();
  }, [datasetId]);

  useEffect(() => {
    if (pending || !restoreFocus.current) return;
    restoreFocus.current = false;
    if (document.activeElement === document.body) trigger.current?.focus();
  }, [pending]);

  const handleSelect = async (format: ExportFormat) => {
    if (active.current) return;
    const controller = new AbortController();
    active.current = controller;
    setPhase('downloading');
    try {
      await downloadExport(datasetId, format, exportFilename(datasetName, format), controller.signal, () => {
        // Remove Cancel before the browser starts the irreversible close.
        flushSync(() => setPhase('committing'));
      });
    } catch (err) {
      if (controller.signal.aborted || (err instanceof DOMException && err.name === 'AbortError')) return;
      toast.error(err instanceof Error && !(err instanceof DOMException) && err.message ? err.message : t('export.failed'));
    } finally {
      active.current = null;
      setPhase('idle');
    }
  };

  return (
    <>
      <DropdownMenu>
        <DropdownMenuTrigger asChild disabled={pending}>
          <Button ref={trigger} type="button" variant="outline" size="sm" data-testid="dataset-header-download">
            <Download className="h-4 w-4" />
            {pending ? status : t('actions.download')}
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end">
          {exportFormatsFor(geometryType).map((f) => (
            <Fragment key={f.value}>
              <DropdownMenuItem
                aria-describedby={f.value === 'shp' ? shpLimitsId : undefined}
                onSelect={() => void handleSelect(f.value)}
              >
                {t(f.labelKey)}
              </DropdownMenuItem>
              {f.value === 'shp' && (
                <DropdownMenuLabel id={shpLimitsId} className="max-w-60 pt-0.5 text-xs font-normal text-muted-foreground">
                  {t('export.shpLimits')}
                </DropdownMenuLabel>
              )}
            </Fragment>
          ))}
        </DropdownMenuContent>
      </DropdownMenu>
      <span role="status" className="sr-only">{pending && status}</span>
      {phase === 'downloading' && (
        <Button
          type="button"
          variant="outline"
          size="sm"
          onClick={(event) => {
            restoreFocus.current = event.currentTarget === document.activeElement;
            active.current?.abort();
          }}
          onBlur={() => { restoreFocus.current = false; }}
        >
          {t('export.cancelDownload')}
        </Button>
      )}
    </>
  );
}
