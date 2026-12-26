import { useState } from 'react';
import userEvent from '@testing-library/user-event';
import { toast } from 'sonner';
import { act, render, screen, waitFor, within } from '@/test/test-utils';
import { getStoryDraft } from '@/api/stories';
import { listMyGroups } from '@/api/groups';
import { ApiError, apiFetch } from '@/api/client';
import type { StoryDraftResponse, StoryUpdate } from '@/types/api';
import { StoryDetailsDialog } from '../StoryDetailsDialog';

vi.mock('@/api/stories', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/stories')>()),
  getStoryDraft: vi.fn(),
}));
vi.mock('@/api/client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/client')>()),
  apiFetch: vi.fn(),
  apiFetchBlob: vi.fn(),
}));
vi.mock('@/hooks/use-admin-groups', () => ({ useGroupAdmin: () => false }));
vi.mock('@/api/groups', () => ({ listMyGroups: vi.fn() }));
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

// Radix Select needs these in jsdom.
beforeAll(() => {
  Element.prototype.hasPointerCapture = vi.fn();
  Element.prototype.releasePointerCapture = vi.fn();
  Element.prototype.scrollIntoView = vi.fn();
});

const SURVEYORS = { id: 'g-1', name: 'Surveyors' };
const PLANNERS = { id: 'g-2', name: 'Planners' };

const STORY: StoryDraftResponse = {
  id: 's1',
  title: 'Hurricanes',
  summary: null,
  visibility: 'private',
  created_by: 'me',
  published_at: '2026-10-29T00:00:00Z',
  cover_asset_id: null,
  created_at: '2026-10-29T00:00:00Z',
  updated_at: '2026-10-29T00:00:00Z',
  can_edit: true,
  revision: 1,
  document: { version: 1, chapters: [] },
  groups: [],
};
const RESTRICTED: StoryDraftResponse = { ...STORY, visibility: 'restricted', groups: [SURVEYORS] };

/** A server holding one story, which answers as the API does. */
let server: StoryDraftResponse;
/** The datasets in the story's maps that a new group can't read. */
let unreadable: { dataset_id: string; title: string }[];
const requests = vi.mocked(apiFetch);

function writes() {
  return requests.mock.calls.map(([path, init]) => ({
    path,
    method: init?.method,
    body: JSON.parse(String(init?.body)),
  }));
}

function groupWrite(
  before: StoryDraftResponse,
  ids: string[],
  details?: StoryUpdate,
  reviewed?: string[],
) {
  return {
    path: '/stories/s1/groups/',
    method: 'PUT',
    body: {
      group_ids: ids,
      details,
      ...(reviewed && { confirm: 'share_maps', confirmed_map_ids: reviewed }),
      expected_group_ids: (before.groups ?? []).map((g) => g.id),
      expected_visibility: before.visibility,
    },
  };
}

function serve(story: StoryDraftResponse) {
  server = story;
  unreadable = [];
  vi.mocked(getStoryDraft).mockImplementation(async () => server);
  requests.mockImplementation(async (_path, init) => {
    const body = JSON.parse(String(init?.body));
    const patch = init?.method === 'PATCH';
    if (!patch) {
      const held = (server.groups ?? []).map((g) => g.id);
      const expected = body.expected_group_ids;
      if (
        (expected && (held.length !== expected.length || held.some((id) => !expected.includes(id)))) ||
        (body.expected_visibility && body.expected_visibility !== server.visibility)
      ) {
        throw new ApiError('Conflict', 409, { code: 'stale_write' });
      }
    }
    const details = patch ? body : body.details;
    const groups = patch ? server.groups : [SURVEYORS, PLANNERS].filter((g) => body.group_ids.includes(g.id));
    const visibility = details?.visibility ?? server.visibility;
    const closed = visibility === 'private' || visibility === 'restricted';
    server = { ...server, ...details, groups, visibility: closed ? (groups?.length ? 'restricted' : 'private') : visibility };
    const saved = { ...server, document: null };
    if (patch) return saved;
    return {
      visibility: server.visibility,
      groups,
      story: details ? saved : null,
      shared_map_ids: body.confirmed_map_ids ?? [],
      hidden_datasets: unreadable.map((dataset) => ({ ...dataset, group_ids: body.group_ids })),
    };
  });
}

function Editor({ loaded, onOpenChange }: { loaded: StoryDraftResponse; onOpenChange: (open: boolean) => void }) {
  const [story, setStory] = useState(loaded);
  const [open, setOpen] = useState(true);
  return (
    <StoryDetailsDialog
      story={story}
      open={open}
      onOpenChange={(next) => {
        setOpen(next);
        onOpenChange(next);
      }}
      onSaved={(saved) =>
        setStory((s) => ({
          ...s,
          title: saved.title,
          summary: saved.summary,
          cover_asset_id: saved.cover_asset_id,
          visibility: saved.visibility,
        }))
      }
      onGroupsSaved={(result) => setStory((s) => ({ ...s, visibility: result.visibility, groups: result.groups }))}
    />
  );
}

/** `now` is what the server holds when another editor changed the story after the page loaded it. */
function openDialog(story: StoryDraftResponse, now = story) {
  serve(now);
  const onOpenChange = vi.fn();
  render(<Editor loaded={story} onOpenChange={onOpenChange} />);
  return { user: userEvent.setup(), onOpenChange };
}
type User = ReturnType<typeof userEvent.setup>;

async function addGroup(user: User, name: string) {
  await user.type(await screen.findByRole('combobox', { name: 'Add a group' }), name);
  await user.click(await screen.findByRole('option', { name }));
}
const removeGroup = (user: User, name: string) => user.click(screen.getByRole('button', { name: `Remove ${name}` }));
const saveDetails = (user: User) => user.click(screen.getByRole('button', { name: 'Save details' }));
async function pickVisibility(user: User, name: string) {
  const field = screen.getByRole('combobox', { name: 'Who can read it' });
  await waitFor(() => expect(field).toBeEnabled());
  await user.click(field);
  await user.click(await screen.findByRole('option', { name }));
}

function blockedBy(maps: { id: string; name: string; can_share: boolean }[]) {
  return new ApiError('Conflict', 409, { code: 'maps_narrower_than_story', maps, unreadable_maps: 0 });
}

describe('sharing in the story details dialog', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(listMyGroups).mockResolvedValue([SURVEYORS, PLANNERS]);
  });

  it('removes the last group when the details are saved', async () => {
    const { user, onOpenChange } = openDialog(RESTRICTED);
    await removeGroup(user, 'Surveyors');
    expect(screen.getByText(/Saving removes the last group/)).toBeInTheDocument();
    await saveDetails(user);

    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(writes()).toEqual([groupWrite(RESTRICTED, [])]);
    expect(toast.success).toHaveBeenCalledWith('Groups removed. Only you and admins can read this story.');
  });

  it('names the datasets a new group cannot read, then closes', async () => {
    const { user, onOpenChange } = openDialog(STORY);
    unreadable = [{ dataset_id: 'd-1', title: 'Private parcels' }];
    await addGroup(user, 'Surveyors');
    await saveDetails(user);

    const notice = await screen.findByRole('alertdialog', { name: 'Some data is hidden from these groups' });
    expect(within(notice).getByRole('link', { name: 'Private parcels' })).toHaveAttribute(
      'href',
      '/datasets/d-1#access',
    );
    expect(within(notice).getByText("Can't be opened by: Surveyors")).toBeInTheDocument();
    expect(onOpenChange).not.toHaveBeenCalled();

    await user.click(within(notice).getByRole('button', { name: 'Close' }));
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it('keeps both edits when an older server rejects the combined save', async () => {
    const { user, onOpenChange } = openDialog({ ...STORY, summary: 'Confidential' });
    const summary = screen.getByLabelText('Summary');
    await user.clear(summary);
    await user.type(summary, 'For surveyors');
    await addGroup(user, 'Surveyors');
    requests.mockRejectedValueOnce(new ApiError('Validation failed', 422));
    await saveDetails(user);

    expect(await screen.findByRole('alert')).toHaveTextContent(
      "Couldn't save the details and groups together. Your edits are still here.",
    );
    const write = groupWrite(STORY, ['g-1'], { summary: 'For surveyors' });
    expect(writes()).toEqual([write]);
    expect(server).toMatchObject({ summary: 'Confidential', groups: [] });
    expect(summary).toHaveValue('For surveyors');
    expect(screen.getByRole('button', { name: 'Remove Surveyors' })).toBeEnabled();
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(toast.success).not.toHaveBeenCalled();

    await saveDetails(user);
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(writes()).toEqual([write, write]);
    expect(server).toMatchObject({ summary: 'For surveyors', groups: [SURVEYORS] });
  });

  it('keeps both edits when the server does not confirm the saved details', async () => {
    const { user, onOpenChange } = openDialog(STORY);
    await user.type(screen.getByLabelText('Title'), '!');
    await addGroup(user, 'Surveyors');
    requests.mockResolvedValueOnce({ visibility: 'restricted', groups: [SURVEYORS] });
    await saveDetails(user);

    expect(await screen.findByRole('alert')).toHaveTextContent("Couldn't save the details and groups together.");
    expect(writes()).toEqual([groupWrite(STORY, ['g-1'], { title: 'Hurricanes!' })]);
    expect(screen.getByLabelText('Title')).toHaveValue('Hurricanes!');
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(toast.success).not.toHaveBeenCalled();
  });

  it('saves a new group together with a new title', async () => {
    const { user, onOpenChange } = openDialog(STORY);
    expect(await screen.findByRole('list', { name: 'Groups this story is shared with' })).toBeInTheDocument();
    await user.type(screen.getByLabelText('Title'), ' of 2026');
    await addGroup(user, 'Surveyors');
    expect(screen.getByText(/Saving shares this story with specific groups/)).toBeInTheDocument();
    await saveDetails(user);

    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(writes()).toEqual([groupWrite(STORY, ['g-1'], { title: 'Hurricanes of 2026' })]);
    expect(toast.success).toHaveBeenCalledWith('Details saved', {
      description: 'Groups saved. This story is now shared with specific groups only.',
    });
  });

  it.each([
    { edit: 'groups only', details: undefined },
    { edit: 'groups and a title', details: { title: 'Hurricanes!' } },
  ])('sends only the edits to $edit when autosave refreshes the open dialog', async ({ details }) => {
    serve(STORY);
    const user = userEvent.setup();
    const props = { open: true, onOpenChange: vi.fn(), onSaved: vi.fn(), onGroupsSaved: vi.fn() };
    const { rerender } = render(<StoryDetailsDialog story={STORY} {...props} />);
    await addGroup(user, 'Surveyors');
    if (details) {
      await user.type(screen.getByLabelText('Title'), '! ');
      await user.type(screen.getByLabelText('Summary'), 'Draft');
      await user.clear(screen.getByLabelText('Summary'));
    }

    const fresh = { title: 'Storms', summary: 'New forecast', cover_asset_id: 'forecast' };
    server = { ...server, ...fresh, revision: 2 };
    rerender(<StoryDetailsDialog story={server} {...props} />);
    await saveDetails(user);

    await waitFor(() => expect(props.onOpenChange).toHaveBeenCalledWith(false));
    expect(writes()).toEqual([groupWrite(STORY, ['g-1'], details)]);
    expect(server).toMatchObject({ ...fresh, ...details, groups: [SURVEYORS] });
  });

  it.each([
    { keep: 'neither field', details: undefined },
    { keep: 'the title', details: { title: 'Hurricanes!' } },
    { keep: 'the summary', details: { summary: 'Outlook!' } },
  ])('preserves newer text after autosave when the author keeps edits to $keep', async ({ details }) => {
    serve({ ...STORY, summary: 'Outlook' });
    const user = userEvent.setup();
    const props = { open: true, onOpenChange: vi.fn(), onSaved: vi.fn(), onGroupsSaved: vi.fn() };
    const { rerender } = render(<StoryDetailsDialog story={server} {...props} />);
    await user.type(screen.getByLabelText('Title'), '!');
    await user.type(screen.getByLabelText('Summary'), '!');

    const fresh = { title: 'Storms', summary: 'New forecast' };
    server = { ...server, ...fresh, revision: 2 };
    rerender(<StoryDetailsDialog story={server} {...props} />);
    if (!details?.title) await user.type(screen.getByLabelText('Title'), '{Backspace}');
    if (!details?.summary) await user.type(screen.getByLabelText('Summary'), '{Backspace}');
    await saveDetails(user);

    await waitFor(() => expect(props.onOpenChange).toHaveBeenCalledWith(false));
    expect(writes()).toEqual(details ? [{ path: '/stories/s1', method: 'PATCH', body: details }] : []);
    expect(server).toMatchObject({ ...fresh, ...details });
  });

  it('takes the groups off a restricted story when Private is picked', async () => {
    const { user, onOpenChange } = openDialog(RESTRICTED);
    await pickVisibility(user, 'Private');
    expect(screen.queryByRole('button', { name: 'Remove Surveyors' })).not.toBeInTheDocument();
    await saveDetails(user);

    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(writes()).toEqual([groupWrite(RESTRICTED, [], { visibility: 'private' })]);
    expect(server.visibility).toBe('private');
  });

  it('requires a retry to close a restricted story made public meanwhile', async () => {
    const { user, onOpenChange } = openDialog(RESTRICTED);
    await pickVisibility(user, 'Private');
    server = { ...server, visibility: 'public' };
    await saveDetails(user);

    expect(await screen.findByRole('alert')).toHaveTextContent('The visibility is now Public.');
    expect(server).toEqual({ ...RESTRICTED, visibility: 'public' });
    expect(onOpenChange).not.toHaveBeenCalled();
    await saveDetails(user);
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(server.visibility).toBe('private');
  });

  it('sends Private when it is picked, even if the page already has it', async () => {
    const { user, onOpenChange } = openDialog(STORY);
    await pickVisibility(user, 'Internal');
    await pickVisibility(user, 'Private');
    server = { ...server, visibility: 'public' };
    await saveDetails(user);

    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(writes()).toEqual([{ path: '/stories/s1', method: 'PATCH', body: { visibility: 'private' } }]);
    expect(server.visibility).toBe('private');
  });

  it('says that a restricted story was made public meanwhile when its title is saved', async () => {
    const { user, onOpenChange } = openDialog(RESTRICTED);
    await user.type(screen.getByLabelText('Title'), '!');
    server = { ...server, visibility: 'public' };
    await saveDetails(user);

    expect(await screen.findByRole('alert')).toHaveTextContent('Saved, but the visibility is now Public.');
    expect(screen.getByRole('combobox', { name: 'Who can read it' })).toHaveTextContent('Public');
    expect(toast.success).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalled();
  });

  it('keeps another editor’s summary and cover when saving again after a visibility warning', async () => {
    const { user, onOpenChange } = openDialog(RESTRICTED);
    await user.type(screen.getByLabelText('Title'), '! ');
    server = { ...server, visibility: 'public', summary: ' New forecast ', cover_asset_id: 'forecast' };
    await saveDetails(user);

    expect(await screen.findByRole('alert')).toHaveTextContent('Saved, but the visibility is now Public.');
    expect(screen.getByLabelText('Title')).toHaveValue('Hurricanes!');
    expect(screen.getByLabelText('Summary')).toHaveValue(' New forecast ');
    expect(screen.getByRole('button', { name: 'Remove cover image' })).toBeEnabled();

    await saveDetails(user);
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(writes()).toEqual([{ path: '/stories/s1', method: 'PATCH', body: { title: 'Hurricanes!' } }]);
    expect(server).toMatchObject({ summary: ' New forecast ', cover_asset_id: 'forecast' });
  });

  it('does not reopen a story closed meanwhile when Public was only put back', async () => {
    const { user, onOpenChange } = openDialog({ ...STORY, visibility: 'public' });
    await pickVisibility(user, 'Private');
    await pickVisibility(user, 'Public');
    await user.type(screen.getByLabelText('Title'), '!');
    server = { ...server, visibility: 'private' };
    await saveDetails(user);

    expect(await screen.findByRole('alert')).toHaveTextContent('Saved, but the visibility is now Private.');
    expect(writes()).toEqual([{ path: '/stories/s1', method: 'PATCH', body: { title: 'Hurricanes!' } }]);
    expect(server.visibility).toBe('private');
    expect(onOpenChange).not.toHaveBeenCalled();
  });

  it.each(['public', 'private'] as const)(
    'keeps a story closed after a visibility undo and autosave when the page loaded it as %s',
    async (visibility) => {
      const published = { ...STORY, visibility: 'public' } as const;
      serve(published);
      const user = userEvent.setup();
      const props = { open: true, onOpenChange: vi.fn(), onSaved: vi.fn(), onGroupsSaved: vi.fn() };
      const { rerender } = render(<StoryDetailsDialog story={{ ...STORY, visibility }} {...props} />);
      await pickVisibility(user, 'Private');
      await pickVisibility(user, 'Public');
      await addGroup(user, 'Surveyors');

      server = { ...server, visibility: 'private', revision: 2 };
      rerender(<StoryDetailsDialog story={server} {...props} />);
      await saveDetails(user);

      expect(writes()).toEqual([groupWrite(published, ['g-1'])]);
      expect(server).toMatchObject({ visibility: 'private', groups: [] });
      expect(await screen.findByRole('alert')).toHaveTextContent(/The groups or the visibility changed in the meantime/);
      expect(screen.getByRole('combobox', { name: 'Who can read it' })).toHaveTextContent('Private');
      expect(props.onOpenChange).not.toHaveBeenCalled();

      await pickVisibility(user, 'Public');
      await saveDetails(user);
      expect(writes()).toEqual([
        groupWrite(published, ['g-1']),
        groupWrite(STORY, ['g-1'], { visibility: 'public' }),
      ]);
      expect(server.visibility).toBe('public');
    },
  );

  it.each([
    { change: 'visibility', removed: false, undo: false },
    { change: 'the same removal', removed: true, undo: false },
    { change: 'the same removal and a partial undo', removed: true, undo: true },
  ])('checks the audience before saving a summary after autosave with $change', async ({ removed, undo }) => {
    serve(RESTRICTED);
    const user = userEvent.setup();
    const props = { open: true, onOpenChange: vi.fn(), onSaved: vi.fn(), onGroupsSaved: vi.fn() };
    const { rerender } = render(<StoryDetailsDialog story={RESTRICTED} {...props} />);
    await removeGroup(user, 'Surveyors');
    if (undo) await addGroup(user, 'Planners');
    await user.type(screen.getByLabelText('Summary'), 'Confidential');
    server = { ...(removed ? STORY : RESTRICTED), visibility: 'public', revision: 2 };
    rerender(<StoryDetailsDialog story={server} {...props} />);
    if (undo) await removeGroup(user, 'Planners');
    await saveDetails(user);

    expect(server.summary).toBeNull();
    expect(await screen.findByRole('alert')).toHaveTextContent(/The groups or the visibility changed in the meantime/);
    expect(screen.getByRole('combobox', { name: 'Who can read it' })).toHaveTextContent('Public');
    expect(screen.getByLabelText('Summary')).toHaveValue('Confidential');
    expect(props.onOpenChange).not.toHaveBeenCalled();
  });

  it.each([false, true])('checks Restricted before saving Private after autosave (group removed: %s)', async (removed) => {
    serve(RESTRICTED);
    const user = userEvent.setup();
    const props = { open: true, onOpenChange: vi.fn(), onSaved: vi.fn(), onGroupsSaved: vi.fn() };
    const { rerender } = render(<StoryDetailsDialog story={RESTRICTED} {...props} />);
    await waitFor(() => expect(screen.getByRole('combobox', { name: 'Who can read it' })).toBeEnabled());
    const next = removed ? STORY : RESTRICTED;
    const refreshed = { ...next, visibility: 'public', revision: 2 } as const;
    server = refreshed;
    rerender(<StoryDetailsDialog story={refreshed} {...props} />);

    expect(screen.getByRole('combobox', { name: 'Who can read it' })).toHaveTextContent('Restricted');
    await pickVisibility(user, 'Private');
    await saveDetails(user);
    expect(await screen.findByRole('alert')).toHaveTextContent('The visibility is now Public.');
    expect(server).toEqual(refreshed);
    await saveDetails(user);
    expect(writes()).toEqual([
      groupWrite({ ...next, visibility: 'restricted' }, [], { visibility: 'private' }),
      groupWrite(refreshed, [], { visibility: 'private' }),
    ]);
    expect(server.visibility).toBe('private');
  });

  it.each([
    { added: false, ids: [] },
    { added: true, ids: ['g-2'] },
  ])('removes groups revealed by autosave when picking Private (pending addition: $added)', async ({ added, ids }) => {
    serve({ ...STORY, visibility: 'public' });
    const user = userEvent.setup();
    const props = { open: true, onOpenChange: vi.fn(), onSaved: vi.fn(), onGroupsSaved: vi.fn() };
    const { rerender } = render(<StoryDetailsDialog story={server} {...props} />);
    await waitFor(() => expect(screen.getByRole('combobox', { name: 'Who can read it' })).toBeEnabled());
    if (added) await addGroup(user, 'Planners');
    server = { ...RESTRICTED, revision: 2 };
    rerender(<StoryDetailsDialog story={server} {...props} />);
    expect(screen.getByRole('button', { name: 'Remove Surveyors' })).toBeEnabled();

    await pickVisibility(user, 'Private');
    expect(screen.queryByRole('button', { name: 'Remove Surveyors' })).not.toBeInTheDocument();
    if (added) expect(screen.getByRole('button', { name: 'Remove Planners' })).toBeEnabled();
    else expect(screen.getByText(/Saving removes the last group/)).toBeInTheDocument();
    await saveDetails(user);

    expect(await screen.findByRole('alert')).toHaveTextContent('The visibility is now Restricted.');
    expect(server).toEqual({ ...RESTRICTED, revision: 2 });
    await saveDetails(user);
    expect(writes()).toEqual([
      groupWrite({ ...RESTRICTED, visibility: 'public' }, ids, { visibility: 'private' }),
      groupWrite(RESTRICTED, ids, { visibility: 'private' }),
    ]);
    expect(server).toMatchObject({ visibility: added ? 'restricted' : 'private', groups: added ? [PLANNERS] : [] });
  });

  it.each([
    { change: 'no further edit', keep: true },
    { change: 'another group removed', keep: true },
    { change: 'Planners removed', keep: false },
    { change: 'Planners reselected', keep: true },
    { change: 'Planners revoked', keep: false },
  ])(
    'respects the author’s choice when autosave also adds Planners and Private is picked ($change)',
    async ({ change, keep }) => {
      serve({ ...STORY, visibility: 'public' });
      const user = userEvent.setup();
      const props = { open: true, onOpenChange: vi.fn(), onSaved: vi.fn(), onGroupsSaved: vi.fn() };
      const { rerender } = render(<StoryDetailsDialog story={server} {...props} />);
      await addGroup(user, 'Planners');

      const groups = [SURVEYORS, { ...PLANNERS, name: 'City planners' }];
      if (change === 'another group removed') groups.push({ id: 'g-3', name: 'Engineers' });
      server = { ...RESTRICTED, groups, revision: 2 };
      rerender(<StoryDetailsDialog story={server} {...props} />);
      if (change === 'another group removed') await removeGroup(user, 'Engineers');
      if (change === 'Planners removed' || change === 'Planners reselected') await removeGroup(user, 'City planners');
      if (change === 'Planners reselected') await addGroup(user, 'Planners');
      if (change === 'Planners revoked') {
        server = { ...RESTRICTED, revision: 3 };
        rerender(<StoryDetailsDialog story={server} {...props} />);
      }

      await pickVisibility(user, 'Private');
      expect(screen.queryByRole('button', { name: 'Remove Surveyors' })).not.toBeInTheDocument();
      if (keep) expect(screen.getByRole('button', { name: 'Remove City planners' })).toBeEnabled();
      else expect(screen.getByText(/Saving removes the last group/)).toBeInTheDocument();
      const before = server;
      await saveDetails(user);
      expect(await screen.findByRole('alert')).toHaveTextContent('The visibility is now Restricted.');
      expect(server).toEqual(before);
      await saveDetails(user);
      const ids = keep ? ['g-2'] : [];
      expect(writes()).toEqual([
        groupWrite({ ...before, visibility: 'public' }, ids, { visibility: 'private' }),
        groupWrite(before, ids, { visibility: 'private' }),
      ]);
      expect(server.groups?.map((group) => group.id)).toEqual(ids);
    },
  );

  it.each([
    { visibility: 'public', label: 'Public', refreshFails: false },
    { visibility: 'internal', label: 'Internal', refreshFails: true },
  ] as const)('keeps an undone $label choice out of a retry after a stale group save', async (scenario) => {
    const { visibility, label, refreshFails } = scenario;
    const original = { ...STORY, visibility };
    const { user } = openDialog(original);
    await pickVisibility(user, 'Private');
    await pickVisibility(user, label);
    await addGroup(user, 'Surveyors');
    server = { ...server, visibility: 'private' };
    if (refreshFails) vi.mocked(getStoryDraft).mockRejectedValueOnce(new ApiError('Busy', 503));
    await saveDetails(user);

    expect(writes()).toEqual([groupWrite(original, ['g-1'])]);
    expect(server.visibility).toBe('private');
    if (refreshFails) {
      expect(screen.getByRole('button', { name: 'Save details' })).toBeDisabled();
      await user.click(await screen.findByRole('button', { name: 'Try again' }));
    }
    expect(await screen.findByRole('alert')).toHaveTextContent(/The groups or the visibility changed in the meantime/);
    expect(screen.getByRole('combobox', { name: 'Who can read it' })).toHaveTextContent('Private');

    await saveDetails(user);
    expect(writes()).toEqual([groupWrite(original, ['g-1']), groupWrite(STORY, ['g-1'])]);
    expect(server.visibility).toBe('restricted');
  });

  it('shows hidden data after retrying a group change at the new visibility', async () => {
    const { user, onOpenChange } = openDialog({ ...STORY, visibility: 'internal' });
    unreadable = [{ dataset_id: 'd-1', title: 'Private parcels' }];
    await user.type(screen.getByLabelText('Title'), '!');
    await addGroup(user, 'Surveyors');
    server = { ...server, visibility: 'private' };
    await saveDetails(user);

    expect(await screen.findByRole('alert')).toHaveTextContent(/The groups or the visibility changed in the meantime/);
    expect(server).toEqual(STORY);
    expect(onOpenChange).not.toHaveBeenCalled();
    await saveDetails(user);
    const notice = await screen.findByRole('alertdialog', { name: 'Some data is hidden from these groups' });
    expect(within(notice).getByRole('link', { name: 'Private parcels' })).toBeInTheDocument();
    expect(server).toMatchObject({ title: 'Hurricanes!', groups: [SURVEYORS], visibility: 'restricted' });
    await user.click(within(notice).getByRole('button', { name: 'Close' }));
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it('shows the visibility returned by a combined save and applies both updates to the editor', async () => {
    const { user, onOpenChange } = openDialog(RESTRICTED);
    await removeGroup(user, 'Surveyors');
    await user.type(screen.getByLabelText('Summary'), ' Outlook ');
    requests.mockImplementationOnce(async () => {
      server = { ...STORY, title: ' Storms ', summary: 'Outlook', cover_asset_id: 'storms', visibility: 'public' };
      return { visibility: server.visibility, groups: [], story: { ...server, document: null } };
    });
    await saveDetails(user);

    expect(await screen.findByRole('alert')).toHaveTextContent('Saved, but the visibility is now Public.');
    expect(screen.getByLabelText('Title')).toHaveValue(' Storms ');
    expect(screen.getByLabelText('Summary')).toHaveValue('Outlook');
    expect(screen.getByRole('button', { name: 'Remove cover image' })).toBeEnabled();
    expect(screen.getByRole('combobox', { name: 'Who can read it' })).toHaveTextContent('Public');
    expect(screen.queryByRole('button', { name: 'Remove Surveyors' })).not.toBeInTheDocument();
    expect(toast.success).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalled();

    await saveDetails(user);
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(writes()).toEqual([groupWrite(RESTRICTED, [], { summary: 'Outlook' })]);
    expect(server).toMatchObject({ title: ' Storms ', cover_asset_id: 'storms' });
  });

  it('reports no change by someone else when a wider visibility is refused', async () => {
    const { user } = openDialog(RESTRICTED);
    requests.mockRejectedValueOnce(new ApiError('Nope', 500));
    await removeGroup(user, 'Surveyors');
    await pickVisibility(user, 'Public');
    await saveDetails(user);

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('Nope');
    expect(alert).not.toHaveTextContent('the visibility is now');
  });

  it('narrows the visibility and removes groups together', async () => {
    const internal = { ...RESTRICTED, visibility: 'internal' } as const;
    const { user, onOpenChange } = openDialog(internal);
    await pickVisibility(user, 'Private');
    await removeGroup(user, 'Surveyors');
    await saveDetails(user);

    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(writes()).toEqual([groupWrite(internal, [], { visibility: 'private' })]);
    expect(server.visibility).toBe('private');
  });

  it('removes a group and widens visibility together', async () => {
    const { user, onOpenChange } = openDialog(RESTRICTED);
    await removeGroup(user, 'Surveyors');
    await pickVisibility(user, 'Internal');
    await saveDetails(user);

    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(writes()).toEqual([groupWrite(RESTRICTED, [], { visibility: 'internal' })]);
    expect(toast.success).toHaveBeenCalledWith('Details saved', { description: 'Groups saved.' });
  });

  it('keeps the visibility picked when someone else changed it before the groups were saved', async () => {
    const { user, onOpenChange } = openDialog(RESTRICTED);
    await removeGroup(user, 'Surveyors');
    await pickVisibility(user, 'Public');
    server = { ...server, visibility: 'internal' };
    await saveDetails(user);

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent(/The groups or the visibility changed in the meantime/);
    // The field still shows Public, so the alert names what the story is now.
    expect(alert).toHaveTextContent('The visibility is now Internal.');
    expect(server).toEqual({ ...RESTRICTED, visibility: 'internal' });
    expect(screen.getByRole('combobox', { name: 'Who can read it' })).toHaveTextContent('Public');

    await saveDetails(user);
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(server.visibility).toBe('public');
    expect(toast.success).toHaveBeenCalledWith('Details saved', { description: 'Groups saved.' });
  });

  it('widens visibility and adds a group together', async () => {
    const { user, onOpenChange } = openDialog(STORY);
    await addGroup(user, 'Surveyors');
    await pickVisibility(user, 'Internal');
    await saveDetails(user);

    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(writes()).toEqual([groupWrite(STORY, ['g-1'], { visibility: 'internal' })]);
  });

  it('keeps the confidential summary and group removal together after a refusal', async () => {
    const { user, onOpenChange } = openDialog(RESTRICTED);
    requests.mockRejectedValueOnce(new ApiError('Busy', 409));
    await user.type(screen.getByLabelText('Summary'), 'Confidential');
    await pickVisibility(user, 'Private');
    await saveDetails(user);

    const write = groupWrite(RESTRICTED, [], { summary: 'Confidential', visibility: 'private' });
    expect(await screen.findByRole('alert')).toHaveTextContent("Couldn't save the details and groups together.");
    expect(writes()).toEqual([write]);
    expect(server).toEqual(RESTRICTED);
    expect(screen.getByLabelText('Summary')).toHaveValue('Confidential');
    expect(screen.getByRole('combobox', { name: 'Who can read it' })).toHaveTextContent('Private');
    expect(screen.queryByRole('button', { name: 'Remove Surveyors' })).not.toBeInTheDocument();
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(toast.success).not.toHaveBeenCalled();

    await saveDetails(user);
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(writes()).toEqual([write, write]);
    expect(server).toMatchObject({ groups: [], summary: 'Confidential', visibility: 'private' });
  });

  it('keeps out a group an admin removed while the dialog was open', async () => {
    const { user, onOpenChange } = openDialog(RESTRICTED);
    await addGroup(user, 'Planners');
    server = { ...server, visibility: 'private', groups: [] };
    await saveDetails(user);

    expect(await screen.findByRole('alert')).toHaveTextContent(/The groups or the visibility changed in the meantime/);
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(server.groups).toEqual([]);
    // The server's list, with the author's own addition still in it.
    expect(screen.queryByRole('button', { name: 'Remove Surveyors' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Remove Planners' })).toBeInTheDocument();

    await saveDetails(user);
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(server.groups).toEqual([PLANNERS]);
  });

  it('does not reopen a story an admin made private while the dialog was open', async () => {
    const { user, onOpenChange } = openDialog({ ...STORY, visibility: 'internal' });
    await addGroup(user, 'Planners');
    server = { ...server, visibility: 'private' };
    await saveDetails(user);

    expect(await screen.findByRole('alert')).toHaveTextContent(/The groups or the visibility changed in the meantime/);
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(server.groups).toEqual([]);
    expect(screen.getByRole('combobox', { name: 'Who can read it' })).toHaveTextContent('Private');

    await saveDetails(user);
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(server.visibility).toBe('restricted');
  });

  it('requires a fresh read after a stale save when the group refresh fails', async () => {
    const { user, onOpenChange } = openDialog(RESTRICTED);
    await removeGroup(user, 'Surveyors');
    await pickVisibility(user, 'Public');
    await user.type(screen.getByLabelText('Summary'), 'Updated');
    const internal = { ...RESTRICTED, visibility: 'internal' } as const;
    server = internal;
    vi.mocked(getStoryDraft).mockRejectedValueOnce(new ApiError('Busy', 503));
    await saveDetails(user);

    expect(await screen.findByRole('button', { name: 'Try again' })).toBeEnabled();
    expect(screen.getByRole('button', { name: 'Save details' })).toBeDisabled();
    expect(screen.queryByText(/You can still save other details/)).not.toBeInTheDocument();
    expect(server).toEqual(internal);
    expect(onOpenChange).not.toHaveBeenCalled();

    await user.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByText(/The visibility is now Internal/)).toBeInTheDocument();
    expect(screen.getByRole('combobox', { name: 'Who can read it' })).toHaveTextContent('Public');
    await saveDetails(user);
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    const details = { summary: 'Updated', visibility: 'public' } as const;
    expect(writes()).toEqual([groupWrite(RESTRICTED, [], details), groupWrite(internal, [], details)]);
    expect(server).toMatchObject({ ...details, groups: [] });
  });

  it.each([false, true])('checks the audience again after the same group removal (failed refresh: %s)', async (fails) => {
    const { user, onOpenChange } = openDialog(RESTRICTED);
    await user.type(screen.getByLabelText('Summary'), 'Confidential');
    await pickVisibility(user, 'Private');
    server = STORY;
    if (fails) vi.mocked(getStoryDraft).mockRejectedValueOnce(new ApiError('Busy', 503));
    await saveDetails(user);

    if (fails) {
      expect(screen.getByRole('button', { name: 'Save details' })).toBeDisabled();
      await user.click(await screen.findByRole('button', { name: 'Try again' }));
    }
    expect(await screen.findByText('The visibility is now Private.')).toBeInTheDocument();
    expect(server.summary).toBeNull();
    server = RESTRICTED;
    await saveDetails(user);

    const details = { summary: 'Confidential', visibility: 'private' } as const;
    expect(writes()).toEqual([groupWrite(RESTRICTED, [], details), groupWrite(STORY, [], details)]);
    expect(server).toEqual(RESTRICTED);
    expect(await screen.findByText('The visibility is now Restricted.')).toBeInTheDocument();
    expect(onOpenChange).not.toHaveBeenCalled();
    await saveDetails(user);
    expect(server).toMatchObject({ ...details, groups: [] });
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it.each(['restricted', 'internal'] as const)('checks the %s audience after a conflict and a partial undo', async (visibility) => {
    const original = { ...RESTRICTED, visibility };
    const refreshed = visibility === 'restricted' ? STORY : { ...STORY, visibility };
    const { user, onOpenChange } = openDialog(original);
    await removeGroup(user, 'Surveyors');
    await user.type(screen.getByLabelText('Summary'), 'Confidential');
    server = refreshed;
    await saveDetails(user);

    expect(await screen.findByRole('alert')).toHaveTextContent(/The groups or the visibility changed in the meantime/);
    await addGroup(user, 'Planners');
    await removeGroup(user, 'Planners');
    server = original;
    await saveDetails(user);

    const details = { summary: 'Confidential' };
    expect(writes()).toEqual([groupWrite(original, [], details), groupWrite(refreshed, [], details)]);
    expect(server).toEqual(original);
    expect(screen.getByRole('button', { name: 'Remove Surveyors' })).toBeEnabled();
    expect(screen.getByLabelText('Summary')).toHaveValue('Confidential');
    expect(onOpenChange).not.toHaveBeenCalled();
  });

  it('shows a group an admin added while the author was making the story private', async () => {
    const { user, onOpenChange } = openDialog(RESTRICTED);
    await user.type(screen.getByLabelText('Summary'), 'Confidential');
    await pickVisibility(user, 'Private');
    server = { ...server, groups: [SURVEYORS, PLANNERS] };
    await saveDetails(user);

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent("Couldn't save the details and groups together.");
    expect(server).toEqual({ ...RESTRICTED, groups: [SURVEYORS, PLANNERS] });
    expect(alert).toHaveTextContent(/The groups or the visibility changed in the meantime/);
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'Remove Planners' })).toBeInTheDocument();

    await removeGroup(user, 'Planners');
    await saveDetails(user);
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(server).toMatchObject({ summary: 'Confidential', visibility: 'private', groups: [] });
  });

  it('shows maps blocking a wider visibility and keeps the group removal pending', async () => {
    const { user, onOpenChange } = openDialog(RESTRICTED);
    requests.mockRejectedValueOnce(blockedBy([{ id: 'm1', name: 'Private tracks', can_share: false }]));
    await removeGroup(user, 'Surveyors');
    await pickVisibility(user, 'Public');
    await saveDetails(user);

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent(/Widen their visibility first/);
    expect(server).toEqual(RESTRICTED);
    expect(writes()).toEqual([groupWrite(RESTRICTED, [], { visibility: 'public' })]);
    expect(within(alert).getByRole('link', { name: 'Private tracks' })).toBeInTheDocument();
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(screen.getByRole('combobox', { name: 'Who can read it' })).toHaveTextContent('Public');
  });

  it("shares the author's blocking maps only once they confirm", async () => {
    const { user, onOpenChange } = openDialog(STORY);
    requests.mockRejectedValueOnce(blockedBy([{ id: 'm1', name: 'Private tracks', can_share: true }]));
    await user.type(screen.getByLabelText('Title'), '!');
    await addGroup(user, 'Surveyors');
    await saveDetails(user);

    const question = await screen.findByRole('alertdialog', { name: "Some maps can't be read by these groups" });
    expect(within(question).getByRole('link', { name: 'Private tracks' })).toHaveAttribute('href', '/maps/m1');
    expect(within(question).getByText(/stops working through its share link and embed codes/)).toBeInTheDocument();
    expect(writes()).toEqual([groupWrite(STORY, ['g-1'], { title: 'Hurricanes!' })]);
    await user.click(within(question).getByRole('button', { name: 'Share my maps and save' }));

    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(writes()).toEqual([
      groupWrite(STORY, ['g-1'], { title: 'Hurricanes!' }),
      groupWrite(STORY, ['g-1'], { title: 'Hurricanes!' }, ['m1']),
    ]);
    expect(toast.success).toHaveBeenCalledWith('Details saved', {
      description: 'Groups saved, and 1 of your maps is now shared with them.',
    });
  });

  it('asks again for changed maps and sends only the latest reviewed IDs with the draft', async () => {
    const { user, onOpenChange } = openDialog(STORY);
    requests.mockRejectedValueOnce(blockedBy([{ id: 'm1', name: 'Private tracks', can_share: true }]));
    requests.mockRejectedValueOnce(
      blockedBy([
        { id: 'm2', name: 'New tracks', can_share: true },
        { id: 'm3', name: 'New sites', can_share: true },
      ]),
    );
    await user.type(screen.getByLabelText('Title'), '!');
    await addGroup(user, 'Surveyors');
    await saveDetails(user);
    await user.click(await screen.findByRole('button', { name: 'Share my maps and save' }));

    const updated = await screen.findByRole('alertdialog');
    expect(within(updated).getByRole('link', { name: 'New tracks' })).toBeInTheDocument();
    expect(within(updated).getByRole('link', { name: 'New sites' })).toBeInTheDocument();
    expect(within(updated).queryByText('Private tracks')).not.toBeInTheDocument();
    expect(server).toEqual(STORY);
    expect(onOpenChange).not.toHaveBeenCalled();
    await user.click(within(updated).getByRole('button', { name: 'Share my maps and save' }));

    const details = { title: 'Hurricanes!' };
    expect(writes()).toEqual([
      groupWrite(STORY, ['g-1'], details),
      groupWrite(STORY, ['g-1'], details, ['m1']),
      groupWrite(STORY, ['g-1'], details, ['m2', 'm3']),
    ]);
    expect(server).toMatchObject({ ...details, groups: [SURVEYORS] });
  });

  it('keeps the draft for a fresh save without confirmation when no maps remain', async () => {
    const { user, onOpenChange } = openDialog(STORY);
    requests.mockRejectedValueOnce(blockedBy([{ id: 'm1', name: 'Private tracks', can_share: true }]));
    requests.mockRejectedValueOnce(blockedBy([]));
    await user.type(screen.getByLabelText('Title'), '!');
    await addGroup(user, 'Surveyors');
    await saveDetails(user);
    await user.click(await screen.findByRole('button', { name: 'Share my maps and save' }));

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'No maps need sharing now. Review your edits and save again.',
    );
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
    expect(screen.getByLabelText('Title')).toHaveValue('Hurricanes!');
    expect(screen.getByRole('button', { name: 'Remove Surveyors' })).toBeInTheDocument();
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(server).toEqual(STORY);
    await saveDetails(user);
    expect(writes().at(-1)).toEqual(groupWrite(STORY, ['g-1'], { title: 'Hurricanes!' }));
    expect(server).toMatchObject({ title: 'Hurricanes!', groups: [SURVEYORS] });
  });

  it('keeps both edits if the confirmed save is refused', async () => {
    const { user, onOpenChange } = openDialog(STORY);
    requests.mockRejectedValueOnce(blockedBy([{ id: 'm1', name: 'Private tracks', can_share: true }]));
    requests.mockRejectedValueOnce(new ApiError('Nope', 500));
    await user.type(screen.getByLabelText('Title'), '!');
    await addGroup(user, 'Surveyors');
    await saveDetails(user);
    await user.click(await screen.findByRole('button', { name: 'Share my maps and save' }));

    expect(await screen.findByRole('alert')).toHaveTextContent('Nope');
    expect(writes()).toEqual([
      groupWrite(STORY, ['g-1'], { title: 'Hurricanes!' }),
      groupWrite(STORY, ['g-1'], { title: 'Hurricanes!' }, ['m1']),
    ]);
    expect(toast.success).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(server).toEqual(STORY);
  });

  it('says the groups are not saved when the map question is cancelled', async () => {
    const { user, onOpenChange } = openDialog(STORY);
    requests.mockRejectedValue(blockedBy([{ id: 'm2', name: 'Their tracks', can_share: false }]));
    await addGroup(user, 'Surveyors');
    await saveDetails(user);

    const question = await screen.findByRole('alertdialog', { name: "Some maps can't be read by these groups" });
    expect(within(question).getByText("(you can't share this map)")).toBeInTheDocument();
    expect(within(question).queryByRole('button', { name: 'Share my maps and save' })).not.toBeInTheDocument();
    await user.click(within(question).getByRole('button', { name: 'Cancel' }));

    expect(await screen.findByRole('alert')).toHaveTextContent("The group change isn't saved yet.");
    expect(screen.getByRole('button', { name: 'Remove Surveyors' })).toBeInTheDocument();
    expect(onOpenChange).not.toHaveBeenCalled();
  });

  it('asks before Escape, X or Cancel drops a sharing change', async () => {
    const { user, onOpenChange } = openDialog(RESTRICTED);
    await removeGroup(user, 'Surveyors');
    for (const leave of [
      () => user.keyboard('{Escape}'),
      () => user.click(screen.getByRole('button', { name: 'Close' })),
      () => user.click(screen.getByRole('button', { name: 'Cancel' })),
    ]) {
      await leave();
      const question = await screen.findByRole('alertdialog', { name: 'Close without saving who has access?' });
      expect(onOpenChange).not.toHaveBeenCalled();
      await user.click(within(question).getByRole('button', { name: 'Keep editing' }));
    }
    await user.keyboard('{Escape}');
    await user.click(await screen.findByRole('button', { name: 'Discard changes' }));
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(writes()).toEqual([]);
  });

  it('asks before Escape drops an explicit Private choice after autosave', async () => {
    serve(STORY);
    const user = userEvent.setup();
    const props = { open: true, onOpenChange: vi.fn(), onSaved: vi.fn(), onGroupsSaved: vi.fn() };
    const { rerender } = render(<StoryDetailsDialog story={STORY} {...props} />);
    await pickVisibility(user, 'Internal');
    await pickVisibility(user, 'Private');
    server = { ...server, visibility: 'public', revision: 2 };
    rerender(<StoryDetailsDialog story={server} {...props} />);

    await user.keyboard('{Escape}');
    expect(props.onOpenChange).not.toHaveBeenCalled();
    const question = await screen.findByRole('alertdialog', { name: 'Close without saving who has access?' });
    await user.click(within(question).getByRole('button', { name: 'Keep editing' }));
    expect(writes()).toEqual([]);
    await saveDetails(user);

    expect(writes()).toEqual([{ path: '/stories/s1', method: 'PATCH', body: { visibility: 'private' } }]);
    expect(server.visibility).toBe('private');
    expect(props.onOpenChange).toHaveBeenCalledWith(false);
  });

  it('closes without asking when the author puts Public back and presses Escape', async () => {
    const { user, onOpenChange } = openDialog({ ...STORY, visibility: 'public' });
    await pickVisibility(user, 'Private');
    await pickVisibility(user, 'Public');
    await user.keyboard('{Escape}');

    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
    expect(writes()).toEqual([]);
  });

  it('asks before Cancel discards a visibility change alone', async () => {
    const { user, onOpenChange } = openDialog(STORY);
    await pickVisibility(user, 'Public');
    await user.click(screen.getByRole('button', { name: 'Cancel' }));
    const question = await screen.findByRole('alertdialog', { name: 'Close without saving who has access?' });
    expect(onOpenChange).not.toHaveBeenCalled();
    await user.click(within(question).getByRole('button', { name: 'Discard changes' }));
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(writes()).toEqual([]);
  });

  it('stays open while a save runs, so its refusal is seen', async () => {
    const { user, onOpenChange } = openDialog(STORY);
    let refuse!: (error: Error) => void;
    requests.mockReturnValue(new Promise((_resolve, reject) => { refuse = reject; }));
    await addGroup(user, 'Surveyors');
    await pickVisibility(user, 'Internal');
    await saveDetails(user);

    expect(screen.getByRole('button', { name: 'Cancel' })).toBeDisabled();
    expect(screen.getByLabelText('Title')).toBeDisabled();
    expect(screen.getByLabelText('Summary')).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Choose a cover image' })).toBeDisabled();
    expect(screen.getByRole('combobox', { name: 'Who can read it' })).toBeDisabled();
    await user.keyboard('{Escape}');
    await user.click(screen.getByRole('button', { name: 'Close' }));
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
    expect(onOpenChange).not.toHaveBeenCalled();

    refuse(new ApiError('Nope', 500));
    expect(await screen.findByRole('alert')).toHaveTextContent('Nope');
    expect(writes()).toEqual([groupWrite(STORY, ['g-1'], { visibility: 'internal' })]);
    expect(screen.getByRole('button', { name: 'Cancel' })).toBeEnabled();
  });

  it('says who still reads a story made private when a group was added elsewhere', async () => {
    const { user, onOpenChange } = openDialog({ ...STORY, visibility: 'internal' });
    await pickVisibility(user, 'Private');
    server = { ...server, groups: [PLANNERS] };
    await saveDetails(user);

    expect(await screen.findByRole('alert')).toHaveTextContent(/the story isn't private: .*: Planners\./);
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(toast.success).not.toHaveBeenCalled();
    expect(screen.getByRole('combobox', { name: 'Who can read it' })).toHaveTextContent('Restricted');

    requests.mockClear();
    await removeGroup(user, 'Planners');
    await saveDetails(user);
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(writes()).toEqual([groupWrite({ ...RESTRICTED, groups: [PLANNERS] }, [])]);
    expect(server.visibility).toBe('private');
  });

  it.each([
    ['shows no group', []],
    ['shows a group', [SURVEYORS]],
  ])("says the group list couldn't be checked when it %s", async (_label, groups) => {
    const { user, onOpenChange } = openDialog({ ...STORY, visibility: 'internal', groups });
    await pickVisibility(user, 'Private');
    server = { ...server, groups: [...groups, PLANNERS] };
    vi.mocked(getStoryDraft).mockRejectedValueOnce(new ApiError('Nope', 500));
    await saveDetails(user);

    expect(await screen.findByRole('alert')).toHaveTextContent(/the list of groups couldn't be checked/);
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(toast.success).not.toHaveBeenCalled();
    expect(screen.queryByRole('combobox', { name: 'Add a group' })).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByRole('button', { name: 'Remove Planners' })).toBeEnabled();
  });

  it('ignores a late group list when the dialog has already reopened', async () => {
    let answer!: (draft: StoryDraftResponse) => void;
    serve({ ...RESTRICTED, groups: [PLANNERS] });
    vi.mocked(getStoryDraft).mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }));
    const onGroupsSaved = vi.fn();
    const dialog = (open: boolean) => (
      <StoryDetailsDialog
        story={STORY}
        open={open}
        onOpenChange={vi.fn()}
        onSaved={vi.fn()}
        onGroupsSaved={onGroupsSaved}
      />
    );
    const { rerender } = render(dialog(true));
    rerender(dialog(false));
    rerender(dialog(true));
    await waitFor(() => expect(onGroupsSaved).toHaveBeenCalledWith({ visibility: 'restricted', groups: [PLANNERS] }));

    await act(async () => answer(RESTRICTED));
    expect(onGroupsSaved).toHaveBeenCalledTimes(1);
  });

  it('keeps a pending edit when Strict Mode replays the initial group read', async () => {
    let answer!: (draft: StoryDraftResponse) => void;
    serve(STORY);
    vi.mocked(getStoryDraft).mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }));
    render(<Editor loaded={STORY} onOpenChange={vi.fn()} />, { reactStrictMode: true });
    const user = userEvent.setup();
    await waitFor(() => expect(screen.getByRole('button', { name: 'Save details' })).toBeEnabled());
    await addGroup(user, 'Planners');
    await act(async () => answer(RESTRICTED));
    await saveDetails(user);

    expect(writes()).toEqual([groupWrite(STORY, ['g-2'])]);
  });

  it('offers no visibility until the groups are read, so Private takes them all off', async () => {
    let answer!: (draft: StoryDraftResponse) => void;
    serve(RESTRICTED);
    vi.mocked(getStoryDraft).mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }));
    render(<Editor loaded={STORY} onOpenChange={vi.fn()} />);
    const user = userEvent.setup();
    expect(screen.getByRole('combobox', { name: 'Who can read it' })).toBeDisabled();

    answer(RESTRICTED);
    await pickVisibility(user, 'Private');
    await saveDetails(user);
    await waitFor(() => expect(writes()).toEqual([groupWrite(RESTRICTED, [], { visibility: 'private' })]));
    expect(server.visibility).toBe('private');
  });

  it('keeps the summary through a retry and never restores a group removed before opening', async () => {
    vi.mocked(getStoryDraft).mockRejectedValueOnce(new ApiError('Busy', 503));
    const { user, onOpenChange } = openDialog(RESTRICTED, STORY);
    await user.type(screen.getByLabelText('Summary'), 'For planners');
    expect(screen.getByRole('combobox', { name: 'Who can read it' })).toBeDisabled();
    expect(screen.queryByRole('combobox', { name: 'Add a group' })).not.toBeInTheDocument();
    expect(screen.getByRole('alert')).toHaveTextContent("Couldn't check who can read this story.");

    await user.click(screen.getByRole('button', { name: 'Try again' }));
    await addGroup(user, 'Planners');
    expect(screen.queryByRole('button', { name: 'Remove Surveyors' })).not.toBeInTheDocument();
    expect(screen.getByRole('combobox', { name: 'Who can read it' })).toHaveTextContent('Private');
    expect(writes()).toEqual([]);
    await saveDetails(user);

    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(writes()).toEqual([groupWrite(STORY, ['g-2'], { summary: 'For planners' })]);
    expect(server.groups).toEqual([PLANNERS]);
  });

  it('saves only the details after the author undoes a group change', async () => {
    const { user } = openDialog(STORY);
    await addGroup(user, 'Surveyors');
    await removeGroup(user, 'Surveyors');
    await user.type(screen.getByLabelText('Title'), '!');
    await saveDetails(user);
    expect(writes()).toEqual([{ path: '/stories/s1', method: 'PATCH', body: { title: 'Hurricanes!' } }]);
  });

  it('saves only the changed details when sharing cannot be refreshed', async () => {
    vi.mocked(getStoryDraft).mockRejectedValueOnce(new ApiError('Busy', 503));
    const { user, onOpenChange } = openDialog(RESTRICTED, STORY);
    await user.type(screen.getByLabelText('Title'), '!');
    await saveDetails(user);

    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(writes()).toEqual([{ path: '/stories/s1', method: 'PATCH', body: { title: 'Hurricanes!' } }]);
    expect(server.groups).toEqual([]);
  });

  it('starts from the groups the server has now, not the ones the page loaded', async () => {
    const { user, onOpenChange } = openDialog(RESTRICTED, { ...STORY });
    await addGroup(user, 'Planners');
    expect(screen.queryByRole('button', { name: 'Remove Surveyors' })).not.toBeInTheDocument();
    await saveDetails(user);

    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(writes()).toEqual([groupWrite(STORY, ['g-2'])]);
  });

  it('closes without a question when the sharing is unchanged', async () => {
    const { user, onOpenChange } = openDialog(RESTRICTED);
    await user.type(screen.getByLabelText('Title'), '!');
    await user.keyboard('{Escape}');
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });
});
