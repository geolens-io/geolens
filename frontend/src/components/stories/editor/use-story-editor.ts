import { useCallback, useEffect, useEffectEvent, useMemo, useRef, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { toast } from 'sonner';
import i18n from '@/i18n/i18n';
import {
  discardStoryDraft,
  getStoryDraft,
  publishStory,
  reportStoryWriteError,
  saveStoryDraft,
  type ShareBlockingMaps,
  type StoryConflict,
} from '@/api/stories';
import { useStoryFrameHosts } from '@/components/widgets/embed/frame';
import { queryKeys } from '@/lib/query-keys';
import type { StoryDraftResponse, StorySettings, StoryGroupsResponse, StoryResponse } from '@/types/api';
import { captureAccount } from './same-account';
import {
  applyDraftEdit,
  applySettingsEdit,
  documentBytes,
  buttonsNeedingAttention,
  framesNeedingAttention,
  imagesMissingAlt,
  MAX_DOCUMENT_BYTES,
  type DraftEdit,
  type SettingsEdit,
} from './story-draft';
import { useStoryUploads } from './use-story-uploads';

/** How long the author must stop editing before the draft is saved. */
const AUTOSAVE_DELAY_MS = 2000;

type Sent = Pick<StoryDraftResponse['document'], 'chapters' | 'settings'>;

export type EditorBusy = 'save' | 'publish' | 'sync' | 'discard' | 'reload' | null;

/**
 * The editor's working copy of a story draft. Edits are saved a moment after
 * the author stops, and when the tab is hidden. A save replaces the whole
 * draft against the revision it was loaded at; a write that
 * loses to another tab comes back as a `stale_revision` conflict, which pauses
 * saving until it's resolved, rather than overwriting it. One operation runs
 * at a time, and each drops its response if another account has signed in
 * since it started.
 */
export function useStoryEditor(initial: StoryDraftResponse) {
  const qc = useQueryClient();
  const id = initial.id;
  const [saved, setSaved] = useState(initial);
  const [chapters, setChapters] = useState(initial.document.chapters);
  const [settings, setSettings] = useState<StorySettings | null | undefined>(initial.document.settings);
  const [conflict, setConflict] = useState<StoryConflict | null>(null);
  const [pendingRead, setPendingRead] = useState<{ revision: number; expected: Sent } | null>(null);
  const [busy, setBusy] = useState<EditorBusy>(null);
  // Set when a save fails; the next edit clears it and so lets autosave try again.
  const [failed, setFailed] = useState(false);
  const running = useRef(false);
  // Set from the start of a save before leaving the page until it fails. The
  // page goes once the save succeeds, so an edit made meanwhile would be lost.
  const [leaving, setLeaving] = useState(false);
  const refuseEdits = useRef(false);
  const uploads = useStoryUploads(initial.id);
  // Bumped when the working copy is replaced from the server; the page keys
  // the chapter editor on it, which drops a map choice still loading.
  const [generation, setGeneration] = useState(0);
  // What the author has now, current before the next render: an edit queued
  // from a promise (an upload finishing) is in it while an operation is still
  // awaiting the server.
  const working = useRef({ chapters, settings });
  const putChapters = useCallback((next: typeof chapters) => {
    working.current.chapters = next;
    setChapters(next);
  }, []);
  const putSettings = useCallback((next: typeof settings) => {
    working.current.settings = next;
    setSettings(next);
  }, []);
  // Every adopted draft and every edit makes a new chapters array, so a
  // reference check is the dirty test; it costs nothing per keystroke.
  const dirty = chapters !== saved.document.chapters || settings !== saved.document.settings;

  const missingAlt = useMemo(() => imagesMissingAlt(chapters), [chapters]);
  const incompleteButtons = useMemo(() => buttonsNeedingAttention(chapters), [chapters]);
  const { data: frameHosts } = useStoryFrameHosts();
  const incompleteFrames = useMemo(() => framesNeedingAttention(chapters, frameHosts), [chapters, frameHosts]);
  const tooLarge = useMemo(() => documentBytes(chapters, settings) > MAX_DOCUMENT_BYTES, [chapters, settings]);
  const unsaveable = tooLarge || missingAlt > 0 || incompleteButtons > 0 || incompleteFrames > 0;
  const stale = conflict?.code === 'stale_revision';

  const edit = useCallback((change: DraftEdit) => {
    if (refuseEdits.current) return;
    setFailed(false);
    putChapters(applyDraftEdit(working.current.chapters, change));
  }, [putChapters]);

  const editSettings = useCallback((change: SettingsEdit) => {
    if (refuseEdits.current) return;
    setFailed(false);
    putSettings(applySettingsEdit(working.current.settings, change));
  }, [putSettings]);

  /** Runs one operation with `busy` set; the page disables every trigger while one runs. */
  async function run(kind: Exclude<EditorBusy, null>, body: (same: () => boolean) => Promise<void>) {
    if (running.current) return;
    running.current = true;
    const same = captureAccount();
    setBusy(kind);
    try {
      await body(same);
    } finally {
      running.current = false;
      if (same()) setBusy(null);
    }
  }

  /**
   * Takes a draft the server returned as the saved copy and the working copy.
   * Pass what was sent to keep anything typed since: each part of the working
   * copy is replaced only if it's still what was sent.
   */
  function adopt(draft: StoryDraftResponse, sent?: Sent) {
    setSaved(draft);
    if (sent) {
      if (working.current.chapters === sent.chapters) putChapters(draft.document.chapters);
      if (working.current.settings === sent.settings) putSettings(draft.document.settings);
    } else {
      // An upload still running would land its image in the replacement.
      uploads.cancelAll();
      setFailed(false);
      putChapters(draft.document.chapters);
      putSettings(draft.document.settings);
      setGeneration((g) => g + 1);
    }
  }

  function fail(err: unknown, fallbackKey: string, same: () => boolean) {
    if (same()) reportStoryWriteError(err, fallbackKey, setConflict);
  }

  async function persist(revision: number, same: () => boolean): Promise<StoryDraftResponse | null> {
    const sent = { chapters, settings };
    try {
      const draft = await saveStoryDraft(id, revision, sent.chapters, sent.settings);
      if (!same()) return null;
      adopt(draft, sent);
      setConflict(null);
      setFailed(false);
      qc.invalidateQueries({ queryKey: queryKeys.stories.all });
      return draft;
    } catch (err) {
      if (same()) setFailed(true);
      fail(err, 'stories:editor.saveFailed', same);
      return null;
    }
  }

  /** Saves the working copy; resolves true when the save went through. */
  const save = async () => {
    let ok = false;
    await run('save', async (same) => {
      ok = (await persist(saved.revision, same)) !== null;
    });
    return ok;
  };

  /** Saves before the page is left, refusing edits from now until the save fails. */
  const saveToLeave = async () => {
    refuseEdits.current = true;
    setLeaving(true);
    if (await save()) return;
    refuseEdits.current = false;
    setLeaving(false);
  };

  const autosave = useEffectEvent(() => void save());
  const canAutosave = dirty && !pendingRead && busy === null && !unsaveable && !uploads.uploading && !stale && !failed;

  useEffect(() => {
    if (!canAutosave) return;
    const timer = setTimeout(autosave, AUTOSAVE_DELAY_MS);
    return () => clearTimeout(timer);
  }, [canAutosave, chapters, settings]);

  // A hidden tab may never come back, so save what's pending now.
  useEffect(() => {
    if (!canAutosave) return;
    const flush = () => {
      if (document.visibilityState === 'hidden') autosave();
    };
    document.addEventListener('visibilitychange', flush);
    window.addEventListener('pagehide', autosave);
    return () => {
      document.removeEventListener('visibilitychange', flush);
      window.removeEventListener('pagehide', autosave);
    };
  }, [canAutosave]);

  /** Saves the working copy over a draft changed elsewhere, at the revision the conflict reported. */
  const overwrite = () =>
    run('save', async (same) => {
      if (conflict?.code !== 'stale_revision') return;
      await persist(conflict.revision, same);
    });

  // Publishing can remove scenes without advancing the revision. Until the
  // draft is read back, autosaving could put those scenes back.
  async function readPublishedDraft(revision: number, expected: Sent, same: () => boolean) {
    let draft: StoryDraftResponse;
    try {
      draft = await getStoryDraft(id);
    } catch {
      if (same()) setPendingRead({ revision, expected });
      return;
    }
    if (!same()) return;
    setPendingRead(null);
    // Adopting a newer revision under a local edit would let autosave
    // overwrite another tab's changes.
    if (
      draft.revision > revision &&
      (working.current.chapters !== expected.chapters || working.current.settings !== expected.settings)
    ) {
      setConflict({ code: 'stale_revision', revision: draft.revision });
      return;
    }
    adopt(draft, expected);
  }

  const retryRead = () =>
    run('sync', async (same) => {
      if (pendingRead) await readPublishedDraft(pendingRead.revision, pendingRead.expected, same);
    });

  /** Publishes the draft; with `share_maps`, first shares the author's maps that block the story's groups. */
  const publish = (confirm?: ShareBlockingMaps) =>
    run('publish', async (same) => {
      let revision = saved.revision;
      // The working copy as it stands when the publish goes out; anything typed
      // after that is kept when the draft is read back.
      let expected: Sent = { chapters, settings };
      if (dirty) {
        const draft = await persist(revision, same);
        if (!draft) return;
        revision = draft.revision;
        expected = draft.document;
      }
      let story: StoryResponse;
      try {
        story = await publishStory(id, revision, confirm);
      } catch (err) {
        fail(err, 'stories:editor.publishFailed', same);
        return;
      }
      if (!same()) return;
      applyStory(story);
      if (confirm) {
        qc.invalidateQueries({ queryKey: queryKeys.maps.all });
        qc.invalidateQueries({ queryKey: queryKeys.maps.detailRoot });
      }
      toast.success(i18n.t(confirm ? 'stories:editor.publishedSharingMaps' : 'stories:editor.published'));
      await readPublishedDraft(revision, expected, same);
    });

  /** Replaces the working copy with a draft from the server, dropping unsaved edits. */
  const replace = (
    kind: 'discard' | 'reload',
    request: () => Promise<StoryDraftResponse>,
    done: string | null,
    failedKey: string,
  ) =>
    run(kind, async (same) => {
      try {
        const draft = await request();
        if (!same()) return;
        adopt(draft);
        setConflict(null);
        if (done) toast.success(i18n.t(done));
      } catch (err) {
        fail(err, failedKey, same);
      }
    });

  const discard = () =>
    replace('discard', () => discardStoryDraft(id, saved.revision), 'stories:editor.discarded', 'stories:editor.discardFailed');
  const reload = () => replace('reload', () => getStoryDraft(id), null, 'stories:editor.reloadFailed');

  /** Takes in a story the server returned after publishing or a details change. */
  const applyStory = useCallback(
    (story: StoryResponse) => {
      setSaved((current) => ({
        ...current,
        title: story.title,
        summary: story.summary,
        visibility: story.visibility,
        cover_asset_id: story.cover_asset_id,
        published_at: story.published_at,
        updated_at: story.updated_at,
      }));
      qc.setQueryData(queryKeys.stories.detail(id), story);
      qc.invalidateQueries({ queryKey: queryKeys.stories.all });
    },
    [qc, id],
  );

  /** Takes in the groups and visibility the server returned after a groups change. */
  const applyGroups = useCallback(
    (result: StoryGroupsResponse) => {
      setSaved((current) => ({ ...current, visibility: result.visibility, groups: result.groups }));
      qc.invalidateQueries({ queryKey: queryKeys.stories.all });
      for (const mapId of result.shared_map_ids ?? []) {
        qc.invalidateQueries({ queryKey: queryKeys.maps.detail(mapId) });
      }
      if (result.shared_map_ids?.length) qc.invalidateQueries({ queryKey: queryKeys.maps.all });
    },
    [qc],
  );

  return {
    story: saved,
    chapters,
    settings,
    dirty,
    failed,
    stale,
    uploads,
    missingAlt,
    incompleteButtons,
    incompleteFrames,
    tooLarge,
    unsaveable,
    canAutosave,
    edit,
    editSettings,
    save,
    saveToLeave,
    leaving,
    overwrite,
    publish,
    readFailed: pendingRead !== null,
    retryRead,
    discard,
    reload,
    applyStory,
    applyGroups,
    busy,
    generation,
    blocked: conflict?.code === 'maps_narrower_than_story' ? conflict : null,
    missingMapIds: conflict?.code === 'story_maps_not_found' ? conflict.mapIds : null,
    clearConflict: () => setConflict(null),
  };
}
