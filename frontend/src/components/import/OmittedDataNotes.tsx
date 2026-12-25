import { useTranslation } from 'react-i18next';
import type { FilePreviewResponse } from '@/types/api';

/** What the uploaded file holds that this import will not bring in. */
export function OmittedDataNotes({ preview }: { preview: FilePreviewResponse }) {
  const { t } = useTranslation('import');
  const leftOut = preview.left_out_formats ?? [];
  return (
    <>
      {preview.attachments_omitted && (
        <p className="mb-3 text-sm text-muted-foreground">{t('preview.attachmentsOmitted')}</p>
      )}
      {leftOut.length > 0 && (
        <p className="mb-3 text-sm text-muted-foreground">
          {t('preview.archiveLeftOut', { formats: leftOut.join(', ') })}
        </p>
      )}
    </>
  );
}
