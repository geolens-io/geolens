import { useEffect, useEffectEvent, useId, useLayoutEffect, useRef, useState, type FormEvent } from 'react';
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
} from '@/api/stories';
import { useTableDraft } from '@/components/dataset/hooks/use-table-draft';
import { Button } from '@/components/ui/button';
import { ConfirmDialog } from '@/components/ui/confirm-dialog';
import {
  Dialog,
  DialogClose,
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
import { isStaleWriteError } from '@/lib/builder/map-write-version';
import { describeRefusal, formatMutationError } from '@/lib/error-map';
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

const GROUPS_SAVED_KEYS: Record<string, string> = {
  restricted: 'groups.savedRestricted',
  private: 'groups.savedPrivate',
};

type HiddenDatasets = NonNullable<StoryGroupsResponse['hidden_datasets']>;

interface SaveFailure {
  reason?: string;
  maps?: MapsBlockingStory;
  stillShared?: GroupRef[];
  changed?: string;
  expectedVisibility?: string;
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
          open={open}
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
  open,
  story,
  onSaved,
  onGroupsSaved,
  onPickerOpenChange,
  onSharingUnsavedChange,
  onSavingChange,
  onClose,
}: {
  open: boolean;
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
  // A chapter autosave can replace the parent's story without changing these inputs.
  const detailBaseline = useRef<StoryDraftResponse | StoryResponse>(story);
  const [title, setTitle] = useState(story.title);
  const [summary, setSummary] = useState(story.summary ?? '');
  const [visibilityBaseline, setVisibilityBaseline] = useState(story.visibility);
  const [picked, setPicked] = useState<StoryVisibility | null>(null);
  const visibility = picked ?? visibilityBaseline;
  // Honor an explicit Private even if another editor has since opened the story.
  // Restoring a wider setting only undoes the edit, even across a chapter autosave.
  const sendsVisibility = picked !== null && (picked !== visibilityBaseline || picked === 'private');
  const [cover, setCover] = useState<string | null>(story.cover_asset_id ?? null);
  // Saving mid-upload would keep the old cover and close the dialog, cancelling the upload.
  const [coverUploading, setCoverUploading] = useState(false);
  const [saving, setSaving] = useState(false);
  useTableDraft(saving, onSavingChange);
  // Replacing groups from the page's copy could restore a group removed since it loaded.
  const [groupRead, setGroupRead] = useState<'loading' | 'ready' | 'failed' | 'stillShared'>('loading');
  const [readAttempt, setReadAttempt] = useState(0);
  const [failure, setFailure] = useState<SaveFailure | null>(null);
  // Maps some chosen group can't read. The groups are saved once the author answers.
  const [groupMaps, setGroupMaps] = useState<MapsBlockingStory | null>(null);
  // Datasets the groups just added can't read, named after the save.
  const [hidden, setHidden] = useState<{ datasets: HiddenDatasets; closes: boolean } | null>(null);

  const currentGroups = story.groups ?? [];
  const groups = useGroupDraft(currentGroups);
  useTableDraft(groups.dirty || sendsVisibility, onSharingUnsavedChange);

  // Another editor can satisfy part of the group edit. Matching the refreshed
  // list alone doesn't mean the author has undone the whole change.
  const [beforeEdit, setBeforeEdit] = useState<{ groups: GroupRef[]; visibility: StoryDraftResponse['visibility'] } | null>(null);
  const checkAudience = beforeEdit !== null;
  const originalAudience = beforeEdit ?? { groups: currentGroups, visibility: visibilityBaseline };

  function groupsDiffer(next: GroupRef[]) {
    const known = new Set(currentGroups.map((g) => g.id));
    return next.length !== known.size || next.some((g) => !known.has(g.id));
  }

  function editGroups(next: GroupRef[]) {
    const undone =
      originalAudience.visibility === visibilityBaseline &&
      originalAudience.visibility === story.visibility &&
      !groupsDiffer(originalAudience.groups) &&
      !groupsDiffer(next);
    setBeforeEdit(undone ? null : originalAudience);
    groups.edit(next);
  }

  /** Refresh the groups and visibility, keeping any pending edits. */
  async function readGroups(signal?: AbortSignal): Promise<GroupRef[] | null> {
    const same = captureAccount();
    const draft = await getStoryDraft(story.id);
    if (signal?.aborted || !same()) return null;
    const read = draft.groups ?? [];
    // An undone selection could look like a new edit against the refreshed visibility.
    if (!sendsVisibility) setPicked(null);
    setVisibilityBaseline(draft.visibility);
    if (draft.visibility !== story.visibility || groupsDiffer(read)) {
      onGroupsSaved({ visibility: draft.visibility, groups: read });
    }
    return read;
  }

  const readOnOpen = useEffectEvent(readGroups);
  useLayoutEffect(() => {
    // Radix can keep the form mounted through the closing animation.
    if (!open) return;
    const controller = new AbortController();
    setGroupRead('loading');
    void readOnOpen(controller.signal)
      .catch(() => null)
      .then((read) => {
        if (!controller.signal.aborted) setGroupRead(read ? 'ready' : 'failed');
      });
    return () => controller.abort();
  }, [open, story.id, readAttempt]);

  const sharingReady = groupRead === 'ready';
  const sharingFailed = groupRead === 'failed' || groupRead === 'stillShared';
  const detailsOnly = !checkAudience && !sendsVisibility;
  const canSave = !!title.trim() && !saving && !coverUploading && (sharingReady || (sharingFailed && detailsOnly));

  function applySavedStory(saved: StoryResponse) {
    // A visibility warning can leave the form open with another editor's changes.
    detailBaseline.current = saved;
    setTitle(saved.title);
    setSummary(saved.summary ?? '');
    setCover(saved.cover_asset_id ?? null);
    onSaved(saved);
  }

  async function save(reviewed?: MapsBlockingStory) {
    if (!canSave) return;
    const body: StoryUpdate = {};
    const baseline = detailBaseline.current;
    if (title.trim() !== baseline.title.trim()) body.title = title.trim();
    if (summary.trim() !== (baseline.summary ?? '').trim()) body.summary = summary.trim() || null;
    if (sendsVisibility) body.visibility = picked;
    if (cover !== (baseline.cover_asset_id ?? null)) body.cover_asset_id = cover;

    const details = Object.keys(body).length ? body : undefined;
    if (!details && !groups.dirty) {
      onClose();
      return;
    }

    const same = captureAccount();
    let answered: StoryResponse['visibility'];
    let savedGroups: StoryGroupsResponse | undefined;
    setFailure(null);
    setSaving(true);
    try {
      if (checkAudience) {
        savedGroups = await setStoryGroups(
          story.id,
          groups.selected.map((g) => g.id),
          reviewed ? 'share_maps' : undefined,
          details,
          reviewed?.maps.map((map) => map.id),
          currentGroups.map((g) => g.id),
          visibilityBaseline,
        );
        if (!same()) return;
        if (details) {
          if (!savedGroups.story) {
            setFailure({ reason: t('details.combinedFailed') });
            return;
          }
          applySavedStory(savedGroups.story);
        }
        groups.reset();
        setBeforeEdit(null);
        onGroupsSaved(savedGroups);
        answered = savedGroups.visibility;
      } else {
        const result = await updateStory(story.id, body);
        if (!same()) return;
        applySavedStory(result);
        answered = result.visibility;
      }
      setVisibilityBaseline(answered);
      setPicked(null);
      // Someone else may have shared the story after this dialog read its groups.
      if (!savedGroups && visibility === 'private' && answered === 'restricted') {
        const read = await readGroups().catch(() => null);
        if (!same()) return;
        if (!read) {
          setGroupRead('stillShared');
          return;
        }
        const stillShared = read.filter((g) => !currentGroups.some((c) => c.id === g.id));
        if (stillShared.length > 0) {
          setFailure({ stillShared });
          return;
        }
      }
    } catch (err) {
      if (!same()) return;
      const conflict = storyConflictFromError(err);
      if (checkAudience && isStaleWriteError(err)) {
        const read = await readGroups().catch(() => null);
        if (!same()) return;
        if (!read) setGroupRead('failed');
        const reason = [details && t('details.combinedFailed'), t('dataset:groupShare.changedElsewhere')]
          .filter(Boolean).join(' ');
        setFailure({ reason, expectedVisibility: sendsVisibility ? visibilityBaseline : undefined });
      } else if (conflict?.code === 'maps_narrower_than_story') {
        if (checkAudience && groups.selected.length && body.visibility !== 'public' && body.visibility !== 'internal') {
          if (conflict.maps.length || conflict.unreadableMaps) {
            setGroupMaps(conflict);
            setFailure({ reason: details ? t('details.combinedFailed') : t('groups.notSaved') });
          } else {
            setGroupMaps(null);
            setFailure({ reason: t('groups.mapsCleared') });
          }
        } else {
          setFailure({ maps: conflict });
        }
      } else if (checkAudience && details) {
        const reason = [t('details.combinedFailed'), describeRefusal(err, {})].filter(Boolean).join(' ');
        setFailure({ reason });
      } else {
        const key = checkAudience ? 'stories:groups.failed' : 'stories:details.saveFailed';
        setFailure({ reason: formatMutationError(key, err) });
      }
      return;
    } finally {
      setSaving(false);
    }

    const sharedMaps = savedGroups?.shared_map_ids?.length ?? 0;
    const hiddenDatasets = savedGroups?.hidden_datasets ?? [];
    const changed = audienceDiffers(visibility, answered);
    if (hiddenDatasets.length > 0) setHidden({ datasets: hiddenDatasets, closes: !changed });
    let groupsNote: string | null = null;
    if (sharedMaps > 0) groupsNote = t('groups.sharedMaps', { count: sharedMaps });
    else if (savedGroups) groupsNote = t(GROUPS_SAVED_KEYS[answered] ?? 'groups.saved');
    if (changed) {
      setFailure({ changed: answered });
      if (sharedMaps > 0) toast.success(groupsNote);
      return;
    }
    if (details) toast.success(t('details.saved'), { description: groupsNote });
    else if (groupsNote) toast.success(groupsNote);
    if (!hiddenDatasets.length) onClose();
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
      <fieldset disabled={saving} className="min-w-0 space-y-4">
        <StoryTextFields title={title} summary={summary} onTitleChange={setTitle} onSummaryChange={setSummary} />
        <div className="space-y-1">
          <Label htmlFor={visibilityId}>{t('details.visibilityLabel')}</Label>
          <Select
            value={visibility}
            // Picking Private takes the groups off, so they have to be here first.
            disabled={!sharingReady || saving}
            onValueChange={(value) => {
              setPicked(value as StoryVisibility);
              setFailure(null);
              if (value === 'private' && (visibilityBaseline === 'restricted' || story.visibility === 'restricted')) {
                setBeforeEdit(originalAudience);
                groups.edit(visibilityBaseline === 'restricted' ? [] : groups.additions);
              }
            }}
          >
            <SelectTrigger id={visibilityId} className="w-full">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {/* A story shared with groups reads back as restricted, which this dialog can't set. */}
              {visibilityBaseline === 'restricted' && (
                <SelectItem value={visibilityBaseline} disabled>
                  {getVisibilityLabel(t, visibilityBaseline)}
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
        {sharingFailed ? (
          <div className="space-y-2">
            <p role="alert" className="text-sm text-destructive">
              {groupRead === 'stillShared'
                ? t('details.stillSharedUnknown')
                : detailsOnly ? t('details.sharingReadFailed') : t('editor.reloadFailed')}
            </p>
            <Button type="button" variant="outline" size="sm" onClick={() => setReadAttempt((n) => n + 1)}>
              {t('common:actions.retry')}
            </Button>
          </div>
        ) : (
          <StoryGroupShare
            visibility={visibility}
            hadGroups={currentGroups.length > 0}
            draft={{ ...groups, edit: editGroups }}
            busy={saving || !sharingReady}
            onEdit={() => setFailure(null)}
            inputRef={pickerRef}
            onPickerOpenChange={onPickerOpenChange}
          />
        )}
        <CoverField storyId={story.id} cover={cover} onChange={setCover} onUploadingChange={setCoverUploading} />
      </fieldset>
      {failure && (
        <div role="alert" className="space-y-2 rounded-md border border-destructive/40 p-3 text-sm">
          {failure.reason && <p>{failure.reason}</p>}
          {/* The field keeps showing the author's pick through a failed refresh and retry. */}
          {failure.expectedVisibility && failure.expectedVisibility !== visibilityBaseline && (
            <p>{t('dataset:groupShare.visibilityNow', { visibility: getVisibilityLabel(t, visibilityBaseline) })}</p>
          )}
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
            ? { label: t('groups.shareMaps'), onClick: () => void save(groupMaps), pending: saving }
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
        <DialogClose asChild>
          <Button type="button" variant="outline" disabled={saving}>
            {t('common:cancel')}
          </Button>
        </DialogClose>
        <Button type="submit" disabled={!canSave}>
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
