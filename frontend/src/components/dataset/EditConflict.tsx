import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';

interface EditConflictProps {
  /** Names the field where the notice stands apart from its editor. */
  field?: string;
  /** What someone else saved, as the page shows it. */
  theirs: string;
  onKeepMine: () => void;
  onTakeTheirs: () => void;
}

/** Someone else's value for a field being edited, and the choice between the two. Phrasing content, so it fits in a heading. */
export function EditConflict({ field, theirs, onKeepMine, onTakeTheirs }: EditConflictProps) {
  const { t } = useTranslation('dataset');
  const message = field ? t('editConflict.changedField', { field }) : t('editConflict.changed');
  return (
    <span
      role="group"
      aria-label={message}
      // Focus lands here, not on an answer: a held or repeated Enter would press it unread.
      tabIndex={-1}
      className="mt-2 block rounded-md outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring border border-warning/30 bg-warning/10 p-2 text-sm font-normal text-foreground"
    >
      <span role="alert" className="block">
        <span className="block">{message}</span>
        <span className="mt-1 block max-h-24 overflow-y-auto whitespace-pre-wrap font-medium [overflow-wrap:anywhere]">
          {theirs || t('editConflict.empty')}
        </span>
      </span>
      <span className="mt-2 flex flex-wrap gap-2">
        <Button type="button" size="sm" variant="outline" onClick={onKeepMine}>{t('editConflict.keepMine')}</Button>
        <Button type="button" size="sm" variant="outline" onClick={onTakeTheirs}>{t('editConflict.takeTheirs')}</Button>
      </span>
    </span>
  );
}
