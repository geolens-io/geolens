import { useCallback, useMemo } from 'react';
import { useDropzone, ErrorCode, type FileError, type FileRejection } from 'react-dropzone';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import { Upload } from 'lucide-react';
import { cn } from '@/lib/utils';
import { buildAcceptMap, deriveFormatBadges } from '@/lib/file-utils';
import { FormatPill, kindFromExtension } from './TypeTag';
import type { DataKind } from '@/types/api';

/** Client-side batch guard. Real caps (per-file size, dataset quota) are server-enforced. */
const MAX_BATCH_FILES = 25;

/**
 * Batch cap = the smaller of the UX limit and remaining quota. Floor at 1 (not
 * 0: react-dropzone treats maxFiles:0 as unlimited) so an at-cap user can still
 * drop one file and get the explicit server quota error + banner. Shared with
 * UploadForm's queued-drop flush so both enforce the same limit.
 */
export function effectiveBatchLimit(remainingQuota: number | null | undefined): number {
  return remainingQuota != null
    ? Math.min(MAX_BATCH_FILES, Math.max(1, remainingQuota))
    : MAX_BATCH_FILES;
}

// Extensions the geospatial-files mode never takes, and the mode that does.
const KIND_ONLY_MODES = [
  { ext: '.3tz', modeKey: 'upload.kindTileset' },
  { ext: '.laz', modeKey: 'upload.kindPointCloud' },
];

const SHAPEFILE_PART = /\.(shp|shx|dbf|prj|cpg|sbn|sbx|qix|qpj|qmd|shp\.xml)$/i;
/** How many file names one rejection message lists. */
const MAX_LISTED_FILES = 3;

/** The shapefile or geodatabase a refused file belongs to, which goes in as one ZIP. */
function zipSource(file: File & { path?: string }, shapefiles: ReadonlyMap<string, string>) {
  const folder = file.path?.split('/').slice(0, -1).find((part) => /\.gdb$/i.test(part));
  if (folder) return { name: folder, reasonKey: 'dropzone.rejectionReason.zipGeodatabase' as const };
  const suffix = SHAPEFILE_PART.exec(file.name);
  const shapefile = suffix && shapefiles.get(file.name.slice(0, suffix.index));
  return shapefile ? { name: shapefile, reasonKey: 'dropzone.rejectionReason.zipShapefile' as const } : null;
}

interface FileDropzoneProps {
  onFilesAccepted: (files: File[]) => void;
  allowedExtensions?: string[];
  maxSizeMb?: number;
  /** Remaining per-user dataset quota; null = unlimited. Caps the batch so the
   *  UI never offers more files than the user can actually create. */
  remainingQuota?: number | null;
  /** The drop takes 3D Tiles tileset archives rather than geospatial files. */
  tileset?: boolean;
  /** The drop takes COPC point clouds. */
  pointcloud?: boolean;
  /** Mode-only extensions the instance allows; only these get a "choose that mode" hint. */
  enabledKindOnlyExtensions?: string[];
}

/** Group deduped extensions by data kind for the format pills */
function groupByKind(extensions: string[], only?: DataKind): { kind: DataKind; ext: string }[] {
  const deduped = deriveFormatBadges(extensions);
  const order: DataKind[] = only ? [only] : ['vector', 'raster', 'table'];
  const groups = new Map<DataKind, string[]>();

  for (const ext of deduped) {
    const kind = only ?? kindFromExtension(ext);
    if (!groups.has(kind)) groups.set(kind, []);
    groups.get(kind)!.push(ext);
  }

  const result: { kind: DataKind; ext: string }[] = [];
  for (const kind of order) {
    for (const ext of groups.get(kind) ?? []) {
      result.push({ kind, ext });
    }
  }
  return result;
}

export function FileDropzone({ onFilesAccepted, allowedExtensions, maxSizeMb, remainingQuota, tileset = false, pointcloud = false, enabledKindOnlyExtensions = [] }: FileDropzoneProps) {
  const { t } = useTranslation('import');

  // Client-side UX guard only; the cap is enforced server-side at
  // upload. Atomic batch enforcement is a deferred worker-side concern.
  const effectiveMaxFiles = effectiveBatchLimit(remainingQuota);

  const accept = useMemo(() => {
    if (!allowedExtensions || allowedExtensions.length === 0) return undefined;
    return buildAcceptMap(allowedExtensions);
  }, [allowedExtensions]);
  // An empty list allows nothing; only a list not yet known accepts every file.
  const rejectAll = allowedExtensions?.length === 0;

  const formatPills = useMemo(() => {
    if (!allowedExtensions || allowedExtensions.length === 0) return [];
    return groupByKind(allowedExtensions, tileset ? 'tiles3d' : pointcloud ? 'pointcloud' : undefined);
  }, [allowedExtensions, tileset, pointcloud]);

  // react-dropzone's own FileError.message is English-only. rejectAll's
  // validator (below) already builds a translated file-invalid-type message;
  // every other code is the library's own built-in check, mapped here.
  const rejectionReason = useCallback((error: FileError): string => {
    switch (error.code) {
      case ErrorCode.FileInvalidType:
        return rejectAll
          ? t('dropzone.unsupportedType')
          : t('dropzone.rejectionReason.fileInvalidType', { types: allowedExtensions?.join(', ') ?? '' });
      case ErrorCode.FileTooLarge:
        return maxSizeMb != null
          ? t('dropzone.rejectionReason.fileTooLarge', { size: maxSizeMb })
          : error.message;
      case ErrorCode.FileTooSmall:
        return t('dropzone.rejectionReason.fileTooSmall');
      case ErrorCode.TooManyFiles:
        return effectiveMaxFiles === 1
          ? t('dropzone.batchLimitOne')
          : t('dropzone.rejectionReason.tooManyFiles', { max: effectiveMaxFiles });
      default:
        return error.message;
    }
  }, [t, rejectAll, allowedExtensions, maxSizeMb, effectiveMaxFiles]);

  const onDropRejected = useCallback((rejections: FileRejection[]) => {
    const zipHints = !tileset && !pointcloud && (allowedExtensions?.includes('.zip') ?? false);
    const shapefiles = new Map<string, string>();
    if (zipHints) {
      for (const { file } of rejections) {
        if (/\.shp$/i.test(file.name)) shapefiles.set(file.name.slice(0, -'.shp'.length), file.name);
      }
    }
    // One message per reason, since a dropped folder can hold dozens of files.
    const namesByReason = new Map<string, Set<string>>();
    const zipErrors = new Map<string, Set<string>>();
    for (const { file, errors } of rejections) {
      const source = zipHints && errors.some((e) => e.code === ErrorCode.FileInvalidType)
        ? zipSource(file, shapefiles)
        : null;
      if (source) {
        const reasons = zipErrors.get(source.name) ?? new Set([t(source.reasonKey)]);
        for (const error of errors) {
          if (error.code !== ErrorCode.FileInvalidType) reasons.add(rejectionReason(error));
        }
        zipErrors.set(source.name, reasons);
        continue;
      }
      const kindOnly = !tileset && !pointcloud && errors.some((e) => e.code === ErrorCode.FileInvalidType)
        ? KIND_ONLY_MODES.find(({ ext }) => file.name.toLowerCase().endsWith(ext) && enabledKindOnlyExtensions.includes(ext))
        : undefined;
      const reason = (kindOnly
        ? [
            t('dropzone.rejectionReason.kindOnly', { ext: kindOnly.ext, mode: t(kindOnly.modeKey) }),
            ...errors.filter((e) => e.code !== ErrorCode.FileInvalidType).map(rejectionReason),
          ]
        : errors.map(rejectionReason)
      ).join(', ');
      namesByReason.set(reason, (namesByReason.get(reason) ?? new Set<string>()).add(file.name));
    }
    // The newest message is on top, so the ones that say what to do come last.
    for (const [name, errors] of zipErrors) {
      const reason = [...errors].join(', ');
      namesByReason.set(reason, (namesByReason.get(reason) ?? new Set<string>()).add(name));
    }
    for (const [reason, unique] of namesByReason) {
      const names = [...unique];
      const listed = names.slice(0, MAX_LISTED_FILES).join(', ');
      const more = names.length - MAX_LISTED_FILES;
      const filename = more > 0 ? t('dropzone.namesAndMore', { names: listed, count: more }) : listed;
      toast.error(t('dropzone.fileRejected', { filename, reason }));
    }
  }, [t, rejectionReason, allowedExtensions, tileset, pointcloud, enabledKindOnlyExtensions]);

  const { getRootProps, getInputProps, isDragActive, isDragReject } =
    useDropzone({
      accept,
      validator: rejectAll
        ? () => ({ code: 'file-invalid-type', message: t('dropzone.unsupportedType') })
        : undefined,
      maxFiles: effectiveMaxFiles,
      maxSize: maxSizeMb ? maxSizeMb * 1024 * 1024 : undefined,
      multiple: true,
      onDrop: (accepted) => {
        if (accepted.length > 0) onFilesAccepted(accepted);
      },
      onDropRejected,
    });

  return (
    <div
      {...getRootProps()}
      className={cn(
        'relative cursor-pointer rounded-2xl border-[1.5px] border-dashed px-8 py-14 text-center transition-[transform,background-color,border-color] duration-200 ease-out',
        'bg-card',
        isDragReject && 'border-destructive bg-destructive/10 scale-[1.005]',
        isDragActive && !isDragReject && 'border-primary bg-primary/5 scale-[1.005]',
        !isDragActive && !isDragReject && 'border-muted-foreground/30 hover:border-muted-foreground/50',
      )}
    >
      <input {...getInputProps({ 'aria-label': t('dropzone.ariaLabel') })} />

      {/* Glyph */}
      <div className="relative mx-auto mb-4 flex h-16 w-16 items-center justify-center rounded-2xl border border-border bg-surface-0 text-primary">
        <Upload className="size-7" strokeWidth={1.8} />
        {/* Dashed outer ring */}
        <span
          className="absolute -inset-1.5 rounded-[20px] border border-dashed border-primary/40 pointer-events-none"
          aria-hidden="true"
        />
      </div>

      <h2
        className={cn(
          'mb-1.5 text-lg font-medium tracking-tight',
          isDragReject && 'text-destructive',
          isDragActive && !isDragReject && 'text-primary',
        )}
      >
        {isDragReject
          ? t('dropzone.unsupportedType')
          : isDragActive
            ? t('dropzone.dropHere')
            : <>
                {t('dropzone.instructions', { defaultValue: 'Drop files here, or' })}{' '}
                <span className="font-semibold text-primary">{t('dropzone.browse', { defaultValue: 'browse' })}</span>{' '}
                {t('dropzone.toUpload', { defaultValue: 'to upload' })}
              </>}
      </h2>

      <p className="mb-5 text-xs text-muted-foreground">
        {tileset
          ? t('dropzone.tilesetSubtext')
          : t('dropzone.subtext', {
              max: effectiveMaxFiles,
              defaultValue: 'GeoLens will detect geometry, CRS, and schema before committing to the catalog. Batches up to {{max}} files.',
            })}
      </p>

      {/* Format pills */}
      {formatPills.length > 0 && (
        <div className="mb-3 flex flex-wrap justify-center gap-1.5">
          {formatPills.map(({ kind, ext }) => (
            <FormatPill key={ext} kind={kind} ext={ext} />
          ))}
        </div>
      )}

      <p className="eyebrow">
        {maxSizeMb != null
          ? t('dropzone.sizeLimitDynamic', { size: maxSizeMb, defaultValue: `Max ${maxSizeMb} MB per file` })
          : t('dropzone.sizeLimit')}{' '}
        · {effectiveMaxFiles === 1 ? t('dropzone.batchLimitOne') : t('dropzone.batchLimit', { max: effectiveMaxFiles })}
      </p>
    </div>
  );
}
