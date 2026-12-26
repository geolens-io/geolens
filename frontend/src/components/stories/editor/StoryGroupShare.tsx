import { useEffect, useId, type RefObject } from 'react';
import { useTranslation } from 'react-i18next';
import { GroupPicker } from '@/components/groups/GroupPicker';
import { LiveAnnouncement } from '@/components/ui/live-announcement';
import { groupEffectKey, type GroupDraft } from '@/hooks/use-group-draft';

interface StoryGroupShareProps {
  /** The visibility picked in the dialog, which saving applies with the groups. */
  visibility: string;
  hadGroups: boolean;
  draft: GroupDraft;
  busy: boolean;
  onEdit: () => void;
  inputRef: RefObject<HTMLInputElement | null>;
  /** Reports the group picker's results list opening and closing. */
  onPickerOpenChange?: (open: boolean) => void;
}

/** The groups a story is shared with. The details dialog's one save applies them. */
export function StoryGroupShare({
  visibility,
  hadGroups,
  draft,
  busy,
  onEdit,
  inputRef,
  onPickerOpenChange,
}: StoryGroupShareProps) {
  const { t } = useTranslation('stories');
  const headingId = useId();
  // Unmounting with the list open would otherwise leave the dialog's Escape blocked.
  useEffect(() => () => onPickerOpenChange?.(false), [onPickerOpenChange]);
  const { selected, edit, announcement, announce } = draft;
  const removesLast = visibility === 'private' && hadGroups && selected.length === 0;

  return (
    <section aria-labelledby={headingId} className="space-y-2">
      <div>
        <h3 id={headingId} className="text-sm font-medium">
          {t('groups.heading')}
        </h3>
        <p className="text-xs text-muted-foreground">{t('groups.help')}</p>
      </div>
      <GroupPicker
        selected={selected}
        selectedLabel={t('groups.selectedLabel')}
        onChange={(next) => {
          onEdit();
          edit(next);
        }}
        onAnnounce={announce}
        busy={busy}
        inputRef={inputRef}
        onOpenChange={onPickerOpenChange}
      />
      <p className="text-xs text-muted-foreground">
        {t(`groups.${removesLast ? 'effectToPrivate' : groupEffectKey(visibility, hadGroups, selected.length > 0)}`)}
      </p>
      <LiveAnnouncement text={announcement.text} trigger={String(announcement.n)} />
    </section>
  );
}
