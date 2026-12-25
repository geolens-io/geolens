import { useEffect, useEffectEvent, useId, useRef, useState, type FormEvent } from 'react';
import { toast } from 'sonner';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router';
import {
  getStoryDraft,
  setStoryGroups,
  sharingMapsClears,
  storyAssetPath,
  storyConflictFromError,
  updateStory,
  type MapsBlockingStory,
  type ShareBlockingMaps,
} from '@/api/stories';
import { useTableDraft } from '@/components/dataset/hooks/use-table-draft';
import { Button } from '@/components/ui/button';
import { ConfirmDialog } from '@/components/ui/confirm-dialog';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Label } from '@/components/ui/label';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { AssetImage } from '@/components/widgets/image/AssetImage';
import { useGroupCloseGuard } from '@/hooks/use-group-close-guard';
import { audienceDiffers, useGroupDraft } from '@/hooks/use-group-draft';
import { getVisibilityLabel } from '@/i18n/labels';
import { formatMutationError } from '@/lib/error-map';
import type {
  GroupRef,
  StoryDraftResponse,
  StoryGroupsResponse,
  StoryResponse,
  StoryUpdate,
  StoryVisibility,
} from '@/types/api';
import { StoryTextFields } from '../StoryTextFields';
import { BlockingMapsList, blockedDescriptionKey } from './BlockingMapsList';
import { captureAccount } from './same-account';
import { StoryGroupShare } from './StoryGroupShare';
import { StoryImagePicker } from './StoryImagePicker';
import { useStoryUploads } from './use-story-uploads';

const VISIBILITIES: StoryVisibility[] = ['private', 'internal', 'public'];

/** How far a visibility reaches without groups; they alone tell private from restricted. */
const reach = (visibility: string) => Math.max(0, VISIBILITIES.indexOf(visibility as StoryVisibility));

const GROUPS_SAVED_KEYS: Record<string, string> = {
  restricted: 'groups.savedRestricted',
  private: 'groups.savedPrivate',
};

type SavedPart = 'groups' | 'details';
type HiddenDatasets = NonNullable<StoryGroupsResponse['hidden_datasets']>;

/** What a save that didn't finish left undone, shown until the next try. */
interface SaveFailure {
  saved: SavedPart | null;
  reason?: string;
  /** Maps narrower than the visibility picked. */
  maps?: MapsBlockingStory;
  /** Everything is saved, but these groups, picked by someone else, still read the story. */
  stillShared?: GroupRef[];
  /** The visibility the server answered with, when someone else changed it. */
  changed?: string | null;
  /** The author still has to answer for the maps, so the groups aren't saved. */
  groupsWait?: boolean;
}

interface StoryDetailsDialogProps {
  story: StoryDraftResponse;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onSaved: (story: StoryResponse) => void;
  /** The groups the server has now, after a save or a fresh read. */
  onGroupsSaved: (result: StoryGroupsResponse) => void;
}

/** Title, summary, visibility, groups and cover. These apply at once, without Publish. */
export function StoryDetailsDialog({ story, open, onOpenChange, onSaved, onGroupsSaved }: StoryDetailsDialogProps) {
  const [pickerOpen, setPickerOpen] = useState(false);
  const [sharingUnsaved, setSharingUnsaved] = useState(false);
  const [saving, setSaving] = useState(false);
  const guard = useGroupCloseGuard(sharingUnsaved, onOpenChange, saving);
  return (
    <Dialog open={open} onOpenChange={guard.onOpenChange}>
      <DialogContent
        className="max-h-[calc(100dvh-2rem)] overflow-y-auto"
        onEscapeKeyDown={(event) => {
          // Escape closes the group picker's results first.
          if (pickerOpen) event.preventDefault();
        }}
      >
        {/* Inside the content, so the form starts from the story each time the dialog opens. */}
        <StoryDetailsForm
          story={story}
          onSaved={onSaved}
          onGroupsSaved={onGroupsSaved}
          onPickerOpenChange={setPickerOpen}
          onSharingUnsavedChange={setSharingUnsaved}
          onSavingChange={setSaving}
          onClose={() => onOpenChange(false)}
        />
        {guard.confirm}
      </DialogContent>
    </Dialog>
  );
}

function StoryDetailsForm({
  story,
  onSaved,
  onGroupsSaved,
  onPickerOpenChange,
  onSharingUnsavedChange,
  onSavingChange,
  onClose,
}: {
  story: StoryDraftResponse;
  onSaved: (story: StoryResponse) => void;
  onGroupsSaved: (result: StoryGroupsResponse) => void;
  onPickerOpenChange: (open: boolean) => void;
  onSharingUnsavedChange: (unsaved: boolean) => void;
  onSavingChange: (saving: boolean) => void;
  onClose: () => void;
}) {
  const { t } = useTranslation('stories');
  const visibilityId = useId();
  const pickerRef = useRef<HTMLInputElement>(null);
  const [title, setTitle] = useState(story.title);
  const [summary, setSummary] = useState(story.summary ?? '');
  const [visibility, setVisibility] = useState<string>(story.visibility);
  const [picked, setPicked] = useState(false);
  // Private is sent even when the page's copy already has it, since the story
  // may have been opened up elsewhere. A wider level that was only put back
  // isn't: it could reopen a story someone else has closed.
  const sendsVisibility = picked && (visibility !== story.visibility || visibility === 'private');
  // A visibility someone else changed, found by a save that then failed.
  const [changedEarlier, setChangedEarlier] = useState<string | null>(null);
  const [cover, setCover] = useState<string | null>(story.cover_asset_id ?? null);
  // Saving mid-upload would keep the old cover and close the dialog, cancelling the upload.
  const [coverUploading, setCoverUploading] = useState(false);
  const [saving, setSaving] = useState(false);
  useTableDraft(saving, onSavingChange);
  // A save sends the whole group list, so it waits for the server's current
  // one: the page's copy could put back a group removed since it loaded.
  const [groupsRead, setGroupsRead] = useState(false);
  const [failure, setFailure] = useState<SaveFailure | null>(null);
  // Maps some chosen group can't read. The groups are saved once the author answers.
  const [groupMaps, setGroupMaps] = useState<MapsBlockingStory | null>(null);
  // Datasets the groups just added can't read, named after the save.
  const [hidden, setHidden] = useState<{ datasets: HiddenDatasets; closes: boolean } | null>(null);

  const currentGroups = story.groups ?? [];
  const groups = useGroupDraft(currentGroups);
  useTableDraft(groups.dirty || visibility !== story.visibility, onSharingUnsavedChange);

  /** Takes over the server's groups, and returns them. */
  async function readGroups(): Promise<GroupRef[] | null> {
    const same = captureAccount();
    const draft = await getStoryDraft(story.id);
    if (!same()) return null;
    const read = draft.groups ?? [];
    const known = new Set(currentGroups.map((g) => g.id));
    if (draft.visibility !== story.visibility || read.length !== known.size || read.some((g) => !known.has(g.id))) {
      onGroupsSaved({ visibility: draft.visibility, groups: read });
      setVisibility((picked) => (picked === story.visibility ? draft.visibility : picked));
    }
    return read;
  }

  const readOnOpen = useEffectEvent(readGroups);
  useEffect(() => {
    // Without an answer the page's list has to do; the save has its own errors.
    void readOnOpen()
      .catch(() => null)
      .then(() => setGroupsRead(true));
  }, []);

  async function save(confirm?: ShareBlockingMaps) {
    const body: StoryUpdate = {};
    if (title.trim() !== story.title) body.title = title.trim();
    if ((summary.trim() || null) !== story.summary) body.summary = summary.trim() || null;
    if (sendsVisibility) body.visibility = visibility as StoryVisibility;
    if (cover !== (story.cover_asset_id ?? null)) body.cover_asset_id = cover;

    const pending: SavedPart[] = [];
    if (Object.keys(body).length > 0) pending.push('details');
    if (groups.dirty) pending.push('groups');
    // Narrowing goes first, so a refusal halfway never leaves a wider audience
    // than either state, and Private narrows whatever the story is now. New
    // groups wait for a wider visibility too: under it they add no readers, so
    // no map has to be shared with them.
    const addsGroups = groups.selected.some((group) => !currentGroups.some((g) => g.id === group.id));
    const detailsFirst =
      sendsVisibility && (visibility === 'private' || reach(visibility) < reach(story.visibility) || addsGroups);
    if (!detailsFirst) pending.reverse();

    const same = captureAccount();
    let saved: SavedPart | null = null;
    let changed = sendsVisibility ? null : changedEarlier;
    let sharedMaps = 0;
    // Each answer replaces the last, so the messages name what the story ended up as.
    let answered = story.visibility;
    let hiddenDatasets: HiddenDatasets = [];
    setFailure(null);
    setChangedEarlier(null);
    setSaving(true);
    try {
      for (const part of pending) {
        if (part === 'details') {
          const result = await updateStory(story.id, body);
          if (!same()) return;
          onSaved(result);
          answered = result.visibility;
          if (sendsVisibility) changed = null;
          changed = changed || audienceDiffers(visibility, answered) ? answered : null;
          setVisibility(result.visibility);
          setPicked(false);
          // Someone else shared the story after this dialog read its groups.
          if (visibility === 'private' && result.visibility === 'restricted' && !groups.dirty) {
            const read = await readGroups().catch(() => null);
            if (!same()) return;
            if (!read) {
              setFailure({ saved: null, reason: t('details.stillSharedUnknown') });
              return;
            }
            const stillShared = read.filter((g) => !currentGroups.some((c) => c.id === g.id));
            if (stillShared.length > 0) {
              setFailure({ saved: null, stillShared });
              return;
            }
          }
        } else {
          const result = await setStoryGroups(story.id, groups.selected.map((g) => g.id), confirm);
          if (!same()) return;
          groups.reset();
          onGroupsSaved(result);
          // A visibility still to be saved stays picked.
          const visibilityWaits = sendsVisibility && !detailsFirst;
          answered = result.visibility;
          changed =
            changed || audienceDiffers(visibilityWaits ? story.visibility : visibility, answered) ? answered : null;
          if (!visibilityWaits) setVisibility(result.visibility);
          setGroupMaps(null);
          hiddenDatasets = result.hidden_datasets ?? [];
          sharedMaps = result.shared_map_ids?.length ?? 0;
        }
        saved = part;
      }
    } catch (err) {
      if (!same()) return;
      const conflict = storyConflictFromError(err);
      const maps = conflict?.code === 'maps_narrower_than_story' ? conflict : undefined;
      const part = pending[saved === null ? 0 : 1];
      if (part === 'groups') {
        setGroupMaps(maps ?? null);
        setFailure({
          saved,
          changed,
          groupsWait: maps !== undefined && saved === null,
          reason: maps ? undefined : formatMutationError('stories:groups.failed', err),
        });
      } else {
        setFailure({
          saved,
          maps,
          changed,
          reason: maps ? undefined : formatMutationError('stories:details.saveFailed', err),
        });
      }
      setChangedEarlier(changed);
      if (sharedMaps > 0) toast.success(t('groups.sharedMaps', { count: sharedMaps }));
      if (hiddenDatasets.length > 0) setHidden({ datasets: hiddenDatasets, closes: false });
      return;
    } finally {
      setSaving(false);
    }
    let groupsNote: string | null = null;
    if (sharedMaps > 0) groupsNote = t('groups.sharedMaps', { count: sharedMaps });
    else if (pending.includes('groups')) groupsNote = t(GROUPS_SAVED_KEYS[answered] ?? 'groups.saved');
    if (changed) {
      setFailure({ saved: null, changed });
      if (sharedMaps > 0) toast.success(groupsNote);
      if (hiddenDatasets.length > 0) setHidden({ datasets: hiddenDatasets, closes: false });
      return;
    }
    if (pending.includes('details')) toast.success(t('details.saved'), { description: groupsNote });
    else if (groupsNote) toast.success(groupsNote);
    if (hiddenDatasets.length > 0) setHidden({ datasets: hiddenDatasets, closes: true });
    else onClose();
  }

  function handleSubmit(event: FormEvent) {
    event.preventDefault();
    void save();
  }

  const canShareMaps = groupMaps !== null && sharingMapsClears(groupMaps);

  return (
    <form onSubmit={handleSubmit} className="space-y-4">
      <DialogHeader>
        <DialogTitle>{t('details.heading')}</DialogTitle>
        <DialogDescription>{t('details.description')}</DialogDescription>
      </DialogHeader>
      <StoryTextFields title={title} summary={summary} onTitleChange={setTitle} onSummaryChange={setSummary} />
      <div className="space-y-1">
        <Label htmlFor={visibilityId}>{t('details.visibilityLabel')}</Label>
        <Select
          value={visibility}
          // Picking Private takes the groups off, so they have to be here first.
          disabled={!groupsRead}
          onValueChange={(value) => {
            setVisibility(value);
            setPicked(true);
            setFailure(null);
            // The groups are what keeps a restricted story open to anyone, so
            // picking Private takes them off, in sight, before the save.
            if (value === 'private' && story.visibility === 'restricted') groups.edit([]);
          }}
        >
          <SelectTrigger id={visibilityId} className="w-full">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {/* A story shared with groups reads back as restricted, which this dialog can't set. */}
            {!VISIBILITIES.includes(story.visibility as StoryVisibility) && (
              <SelectItem value={story.visibility} disabled>
                {getVisibilityLabel(t, story.visibility)}
              </SelectItem>
            )}
            {VISIBILITIES.map((value) => (
              <SelectItem key={value} value={value}>
                {getVisibilityLabel(t, value)}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <p className="text-xs text-muted-foreground">{t('details.visibilityHint')}</p>
      </div>
      <StoryGroupShare
        visibility={visibility}
        hadGroups={currentGroups.length > 0}
        draft={groups}
        busy={saving || !groupsRead}
        onEdit={() => setFailure(null)}
        inputRef={pickerRef}
        onPickerOpenChange={onPickerOpenChange}
      />
      <CoverField storyId={story.id} cover={cover} onChange={setCover} onUploadingChange={setCoverUploading} />
      {failure && (
        <div role="alert" className="space-y-2 rounded-md border border-destructive/40 p-3 text-sm">
          {failure.saved === 'groups' && <p>{t('details.onlyGroupsSaved')}</p>}
          {failure.saved === 'details' && <p>{t('details.onlyDetailsSaved')}</p>}
          {failure.groupsWait && <p>{t('groups.notSaved')}</p>}
          {failure.reason && <p>{failure.reason}</p>}
          {failure.changed && (
            <p>
              {t('dataset:groupShare.audienceDiffers', { visibility: getVisibilityLabel(t, failure.changed) })}
            </p>
          )}
          {failure.stillShared && (
            <p>{t('details.stillShared', { groups: failure.stillShared.map((g) => g.name).join(', ') })}</p>
          )}
          {failure.maps && (
            <>
              <p>{t('details.visibilityBlocked')}</p>
              <BlockingMapsList maps={failure.maps.maps} unreadableMaps={failure.maps.unreadableMaps} />
            </>
          )}
        </div>
      )}
      <ConfirmDialog
        open={groupMaps !== null}
        onOpenChange={(open) => !open && setGroupMaps(null)}
        onCloseAutoFocus={(event) => {
          event.preventDefault();
          pickerRef.current?.focus();
        }}
        title={t('groups.blockedTitle')}
        description={t(blockedDescriptionKey(true, canShareMaps))}
        confirm={
          canShareMaps
            ? { label: t('groups.shareMaps'), onClick: () => void save('share_maps'), pending: saving }
            : undefined
        }
      >
        {groupMaps && (
          <div className="space-y-2 text-sm">
            <BlockingMapsList maps={groupMaps.maps} unreadableMaps={groupMaps.unreadableMaps} sharing />
            {canShareMaps && <p className="text-muted-foreground">{t('groups.sharingRevokesLinks')}</p>}
          </div>
        )}
      </ConfirmDialog>
      <ConfirmDialog
        open={hidden !== null}
        onOpenChange={(open) => {
          if (open) return;
          setHidden(null);
          if (hidden?.closes) onClose();
        }}
        title={t('groups.hiddenTitle')}
        description={t('groups.hiddenDescription')}
        cancelLabel={t('common:close')}
      >
        <ul className="max-h-60 space-y-2 overflow-auto text-sm">
          {hidden?.datasets.map((dataset) => (
            <li key={dataset.dataset_id} className="rounded-md border px-3 py-2">
              <Link
                to={`/datasets/${dataset.dataset_id}#access`}
                target="_blank"
                rel="noopener"
                className="font-medium text-primary underline"
              >
                {dataset.title}
              </Link>
              <p className="text-xs text-muted-foreground">
                {t('groups.hiddenFrom', {
                  groups: dataset.group_ids
                    .map((id) => currentGroups.find((group) => group.id === id)?.name ?? id)
                    .join(', '),
                })}
              </p>
            </li>
          ))}
        </ul>
      </ConfirmDialog>
      <DialogFooter>
        <Button type="button" variant="outline" onClick={onClose} disabled={saving}>
          {t('common:cancel')}
        </Button>
        <Button type="submit" disabled={!title.trim() || saving || coverUploading || !groupsRead}>
          {saving ? t('details.saving') : t('details.save')}
        </Button>
      </DialogFooter>
    </form>
  );
}

function CoverField({
  storyId,
  cover,
  onChange,
  onUploadingChange,
}: {
  storyId: string;
  cover: string | null;
  onChange: (cover: string | null) => void;
  onUploadingChange: (uploading: boolean) => void;
}) {
  const { t } = useTranslation('stories');
  const headingId = useId();
  const uploads = useStoryUploads(storyId);
  useEffect(() => onUploadingChange(uploads.uploading), [onUploadingChange, uploads.uploading]);
  return (
    <section aria-labelledby={headingId} className="space-y-2">
      <h3 id={headingId} className="text-sm font-medium">
        {t('details.cover.heading')}
      </h3>
      <AssetImage
        path={cover ? storyAssetPath(storyId, cover) : null}
        alt={t('details.cover.preview')}
        className="aspect-[2/1] w-full rounded-md object-cover"
        placeholderClassName="aspect-[2/1] w-full"
        fallback={cover ? null : <p className="text-sm text-muted-foreground">{t('details.cover.none')}</p>}
      />
      <div className="flex flex-wrap items-start gap-2">
        <StoryImagePicker
          label={cover ? t('details.cover.replace') : t('details.cover.choose')}
          upload={uploads.get('cover')}
          onPick={(file) => uploads.start('cover', file, (asset) => onChange(asset.id))}
        />
        {cover && (
          <Button type="button" variant="ghost" size="sm" onClick={() => onChange(null)}>
            {t('details.cover.remove')}
          </Button>
        )}
      </div>
      <p className="text-xs text-muted-foreground">{t('details.cover.hint')}</p>
    </section>
  );
}
