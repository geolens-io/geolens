import { useState } from 'react';
import type { GroupRef } from '@/types/api';

/** Which sentence says what saving does to the audience at the current visibility. */
export function groupEffectKey(visibility: string, hadGroups: boolean, hasGroups: boolean) {
  if (visibility === 'private') return hasGroups ? 'effectToRestricted' : 'effectPrivateEmpty';
  if (visibility === 'restricted') return hasGroups || !hadGroups ? 'effectRestricted' : 'effectToPrivate';
  return 'effectKept';
}

const closed = (visibility: string) => visibility === 'private' || visibility === 'restricted';

/**
 * Whether the server answered a save with another audience than the one shown,
 * because someone changed it meanwhile. Private and restricted count as one:
 * the groups decide between them.
 */
export function audienceDiffers(shown: string, answered: string) {
  return closed(shown) ? !closed(answered) : answered !== shown;
}

type GroupEdits = { added: GroupRef[]; removed: string[] };

/**
 * The group list being edited, the server's list as the baseline until the
 * user changes it, and the text a section's one live region announces.
 *
 * The draft keeps the user's additions and removals rather than a whole list,
 * so a refetch shows them applied to the server's current list: a group
 * another editor added or revoked meanwhile stays that way when this one is
 * saved.
 */
export function useGroupDraft(current: GroupRef[]) {
  const [edits, setEdits] = useState<GroupEdits | null>(null);
  const [announcement, setAnnouncement] = useState({ text: '', n: 0 });

  const has = (list: GroupRef[], id: string) => list.some((g) => g.id === id);
  const selected = edits
    ? [
        ...current.filter((g) => !edits.removed.includes(g.id)),
        ...edits.added.filter((g) => !has(current, g.id)),
      ]
    : current;
  const dirty = selected.length !== current.length || selected.some((g) => !has(current, g.id));

  return {
    selected,
    dirty,
    edit: (next: GroupRef[]) =>
      setEdits({
        added: next.filter((g) => !has(current, g.id)),
        removed: current.filter((g) => !has(next, g.id)).map((g) => g.id),
      }),
    reset: () => setEdits(null),
    announcement,
    announce: (text: string) => setAnnouncement((prev) => ({ text, n: prev.n + 1 })),
  };
}

export type GroupDraft = ReturnType<typeof useGroupDraft>;
