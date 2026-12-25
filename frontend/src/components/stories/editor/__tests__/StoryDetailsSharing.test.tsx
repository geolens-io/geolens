import { useState } from 'react';
import userEvent from '@testing-library/user-event';
import { toast } from 'sonner';
import { render, screen, waitFor, within } from '@/test/test-utils';
import { getStoryDraft, setStoryGroups, updateStory } from '@/api/stories';
import { listMyGroups } from '@/api/groups';
import { ApiError } from '@/api/client';
import type { StoryDraftResponse, StoryGroupsResponse, StoryResponse } from '@/types/api';
import { StoryDetailsDialog } from '../StoryDetailsDialog';

vi.mock('@/api/stories', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/stories')>()),
  getStoryDraft: vi.fn(),
  setStoryGroups: vi.fn(),
  updateStory: vi.fn(),
}));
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
const calls: string[] = [];

function serve(story: StoryDraftResponse) {
  server = story;
  unreadable = [];
  calls.length = 0;
  vi.mocked(getStoryDraft).mockImplementation(async () => server);
  vi.mocked(updateStory).mockImplementation(async (_id, body) => {
    calls.push(`details ${JSON.stringify(body)}`);
    const closed = server.groups?.length ? 'restricted' : 'private';
    const visibility = body.visibility === 'private' ? closed : (body.visibility ?? server.visibility);
    server = { ...server, ...(body as Partial<StoryDraftResponse>), visibility };
    return { ...server, document: null } as unknown as StoryResponse;
  });
  vi.mocked(setStoryGroups).mockImplementation(async (_id, ids, confirm) => {
    calls.push(`groups ${ids.join(',')}${confirm ? ` ${confirm}` : ''}`);
    const groups = [SURVEYORS, PLANNERS].filter((g) => ids.includes(g.id));
    const closed = server.visibility === 'private' || server.visibility === 'restricted';
    server = { ...server, groups, visibility: closed ? (groups.length ? 'restricted' : 'private') : server.visibility };
    return {
      visibility: server.visibility,
      groups,
      shared_map_ids: confirm ? ['m1'] : [],
      hidden_datasets: unreadable.map((dataset) => ({ ...dataset, group_ids: ids })),
    } as StoryGroupsResponse;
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
        setStory((s) => ({ ...s, title: saved.title, summary: saved.summary, visibility: saved.visibility }))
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
    expect(calls).toEqual(['groups ']);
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

  it('keeps the details open after that notice when they were refused', async () => {
    const { user, onOpenChange } = openDialog(STORY);
    unreadable = [{ dataset_id: 'd-1', title: 'Private parcels' }];
    vi.mocked(updateStory).mockRejectedValue(new ApiError('Nope', 500));
    await user.type(screen.getByLabelText('Title'), ' of 2026');
    await addGroup(user, 'Surveyors');
    await saveDetails(user);

    const notice = await screen.findByRole('alertdialog', { name: 'Some data is hidden from these groups' });
    await user.click(within(notice).getByRole('button', { name: 'Close' }));

    expect(onOpenChange).not.toHaveBeenCalled();
    expect(screen.getByRole('alert')).toHaveTextContent('Nope');
  });

  it('saves a new group together with a new title', async () => {
    const { user, onOpenChange } = openDialog(STORY);
    expect(await screen.findByRole('list', { name: 'Groups this story is shared with' })).toBeInTheDocument();
    await user.type(screen.getByLabelText('Title'), ' of 2026');
    await addGroup(user, 'Surveyors');
    expect(screen.getByText(/Saving shares this story with specific groups/)).toBeInTheDocument();
    await saveDetails(user);

    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(calls).toEqual(['groups g-1', 'details {"title":"Hurricanes of 2026"}']);
    expect(toast.success).toHaveBeenCalledWith('Details saved', {
      description: 'Groups saved. This story is now shared with specific groups only.',
    });
  });

  it('takes the groups off a restricted story when Private is picked', async () => {
    const { user, onOpenChange } = openDialog(RESTRICTED);
    await pickVisibility(user, 'Private');
    expect(screen.queryByRole('button', { name: 'Remove Surveyors' })).not.toBeInTheDocument();
    await saveDetails(user);

    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(calls).toEqual(['details {"visibility":"private"}', 'groups ']);
    expect(server.visibility).toBe('private');
  });

  it('closes a restricted story that was made public meanwhile when Private is picked', async () => {
    const { user, onOpenChange } = openDialog(RESTRICTED);
    await pickVisibility(user, 'Private');
    server = { ...server, visibility: 'public' };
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
    expect(calls).toEqual(['details {"visibility":"private"}']);
    expect(server.visibility).toBe('private');
  });

  it.each([
    ['its last group is removed', (user: User) => removeGroup(user, 'Surveyors')],
    ['its title is changed', (user: User) => user.type(screen.getByLabelText('Title'), '!')],
  ])('says that a restricted story was made public meanwhile when %s', async (_label, change) => {
    const { user, onOpenChange } = openDialog(RESTRICTED);
    await change(user);
    server = { ...server, visibility: 'public' };
    await saveDetails(user);

    expect(await screen.findByRole('alert')).toHaveTextContent('Saved, but the visibility is now Public.');
    expect(screen.getByRole('combobox', { name: 'Who can read it' })).toHaveTextContent('Public');
    expect(toast.success).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalled();
  });

  it('does not reopen a story closed meanwhile when Public was only put back', async () => {
    const { user, onOpenChange } = openDialog({ ...STORY, visibility: 'public' });
    await pickVisibility(user, 'Private');
    await pickVisibility(user, 'Public');
    await user.type(screen.getByLabelText('Title'), '!');
    server = { ...server, visibility: 'private' };
    await saveDetails(user);

    expect(await screen.findByRole('alert')).toHaveTextContent('Saved, but the visibility is now Private.');
    expect(calls).toEqual(['details {"title":"Hurricanes!"}']);
    expect(server.visibility).toBe('private');
    expect(onOpenChange).not.toHaveBeenCalled();
  });

  it('names the hidden data as well as a visibility changed meanwhile', async () => {
    const { user, onOpenChange } = openDialog({ ...STORY, visibility: 'internal' });
    unreadable = [{ dataset_id: 'd-1', title: 'Private parcels' }];
    await addGroup(user, 'Surveyors');
    server = { ...server, visibility: 'private' };
    await saveDetails(user);

    const notice = await screen.findByRole('alertdialog', { name: 'Some data is hidden from these groups' });
    expect(within(notice).getByRole('link', { name: 'Private parcels' })).toBeInTheDocument();
    await user.click(within(notice).getByRole('button', { name: 'Close' }));
    expect(screen.getByRole('alert')).toHaveTextContent('Saved, but the visibility is now Restricted.');
    expect(onOpenChange).not.toHaveBeenCalled();
  });

  it('keeps naming a visibility changed meanwhile when the title is refused, then saved', async () => {
    const { user, onOpenChange } = openDialog(RESTRICTED);
    vi.mocked(updateStory).mockRejectedValueOnce(new ApiError('Nope', 500));
    await removeGroup(user, 'Surveyors');
    await user.type(screen.getByLabelText('Title'), '!');
    server = { ...server, visibility: 'public' };
    await saveDetails(user);

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('Nope');
    expect(alert).toHaveTextContent('the visibility is now Public.');

    await saveDetails(user);
    await waitFor(() => expect(screen.getByRole('alert')).not.toHaveTextContent('Nope'));
    expect(screen.getByRole('alert')).toHaveTextContent('Saved, but the visibility is now Public.');
    expect(server.title).toBe('Hurricanes!');
    expect(toast.success).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalled();

    await saveDetails(user);
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
  });

  it('reports no change by someone else when a wider visibility is refused', async () => {
    const { user } = openDialog(RESTRICTED);
    vi.mocked(updateStory).mockRejectedValueOnce(new ApiError('Nope', 500));
    await removeGroup(user, 'Surveyors');
    await pickVisibility(user, 'Public');
    await saveDetails(user);

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('Nope');
    expect(alert).not.toHaveTextContent('the visibility is now');
  });

  it('narrows the visibility before it touches the groups', async () => {
    const { user, onOpenChange } = openDialog({ ...STORY, visibility: 'internal', groups: [SURVEYORS] });
    await pickVisibility(user, 'Private');
    await removeGroup(user, 'Surveyors');
    await saveDetails(user);

    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(calls).toEqual(['details {"visibility":"private"}', 'groups ']);
    expect(server.visibility).toBe('private');
  });

  it('removes a group before it widens the visibility', async () => {
    const { user, onOpenChange } = openDialog(RESTRICTED);
    await removeGroup(user, 'Surveyors');
    await pickVisibility(user, 'Internal');
    await saveDetails(user);

    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(calls).toEqual(['groups ', 'details {"visibility":"internal"}']);
    expect(toast.success).toHaveBeenCalledWith('Details saved', { description: 'Groups saved.' });
  });

  it('names the last visibility when it changes twice during one save', async () => {
    const { user } = openDialog({ ...STORY, visibility: 'internal' });
    await user.type(screen.getByLabelText('Title'), '!');
    await addGroup(user, 'Surveyors');
    server = { ...server, visibility: 'private' };
    vi.mocked(updateStory).mockImplementationOnce(
      async () => ({ ...server, title: 'Hurricanes!', visibility: 'internal', document: null }) as unknown as StoryResponse,
    );
    await saveDetails(user);

    expect(await screen.findByRole('alert')).toHaveTextContent('Saved, but the visibility is now Internal.');
  });

  it('reports success when the visibility picked replaces one changed meanwhile', async () => {
    const { user, onOpenChange } = openDialog(RESTRICTED);
    await removeGroup(user, 'Surveyors');
    await pickVisibility(user, 'Public');
    server = { ...server, visibility: 'internal' };
    await saveDetails(user);

    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(server.visibility).toBe('public');
    expect(toast.success).toHaveBeenCalledWith('Details saved', { description: 'Groups saved.' });
  });

  it('says the story is private when a group just added is taken off before the title is saved', async () => {
    const { user, onOpenChange } = openDialog(STORY);
    await user.type(screen.getByLabelText('Title'), '!');
    await addGroup(user, 'Surveyors');
    vi.mocked(updateStory).mockImplementationOnce(
      async () => ({ ...server, title: 'Hurricanes!', visibility: 'private', document: null }) as unknown as StoryResponse,
    );
    await saveDetails(user);

    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(toast.success).toHaveBeenCalledWith('Details saved', {
      description: 'Groups removed. Only you and admins can read this story.',
    });
  });

  it('says a second group is not saved, also after an earlier try found another visibility', async () => {
    const { user } = openDialog({ ...STORY, visibility: 'public' });
    vi.mocked(updateStory).mockRejectedValueOnce(new ApiError('Nope', 500));
    await user.type(screen.getByLabelText('Title'), '!');
    await addGroup(user, 'Surveyors');
    server = { ...server, visibility: 'private' };
    await saveDetails(user);
    expect(await screen.findByRole('alert')).toHaveTextContent('Nope');

    vi.mocked(setStoryGroups).mockRejectedValueOnce(blockedBy([{ id: 'm1', name: 'Tracks', can_share: true }]));
    await addGroup(user, 'Planners');
    await saveDetails(user);
    const question = await screen.findByRole('alertdialog');
    await user.click(within(question).getByRole('button', { name: 'Cancel' }));

    expect(screen.getByRole('alert')).toHaveTextContent("The group change isn't saved yet.");
  });

  it('widens the visibility before it adds a group, which then needs no map shared', async () => {
    const { user, onOpenChange } = openDialog(STORY);
    await addGroup(user, 'Surveyors');
    await pickVisibility(user, 'Internal');
    await saveDetails(user);

    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(calls).toEqual(['details {"visibility":"internal"}', 'groups g-1']);
  });

  it('stays open when the groups are refused after the details were saved', async () => {
    const { user, onOpenChange } = openDialog({ ...STORY, visibility: 'internal', groups: [SURVEYORS] });
    vi.mocked(setStoryGroups).mockRejectedValueOnce(new ApiError('Busy', 409));
    await pickVisibility(user, 'Private');
    await removeGroup(user, 'Surveyors');
    await saveDetails(user);

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent("The other changes are saved. The group change isn't saved yet.");
    expect(alert).toHaveTextContent("Couldn't save the groups");
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(toast.success).not.toHaveBeenCalled();

    // The next save sends only what's left.
    calls.length = 0;
    await saveDetails(user);
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(calls).toEqual(['groups ']);
  });

  it('stays open when the details are refused after the groups were saved', async () => {
    const { user, onOpenChange } = openDialog(RESTRICTED);
    vi.mocked(updateStory).mockRejectedValueOnce(blockedBy([{ id: 'm1', name: 'Private tracks', can_share: false }]));
    await removeGroup(user, 'Surveyors');
    await pickVisibility(user, 'Public');
    await saveDetails(user);

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent("The groups are saved. The other changes aren't saved yet.");
    expect(within(alert).getByRole('link', { name: 'Private tracks' })).toBeInTheDocument();
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(screen.getByRole('combobox', { name: 'Who can read it' })).toHaveTextContent('Public');
  });

  it("shares the author's blocking maps only once they confirm", async () => {
    const { user, onOpenChange } = openDialog(STORY);
    vi.mocked(setStoryGroups).mockRejectedValueOnce(blockedBy([{ id: 'm1', name: 'Private tracks', can_share: true }]));
    await user.type(screen.getByLabelText('Title'), '!');
    await addGroup(user, 'Surveyors');
    await saveDetails(user);

    const question = await screen.findByRole('alertdialog', { name: "Some maps can't be read by these groups" });
    expect(within(question).getByRole('link', { name: 'Private tracks' })).toHaveAttribute('href', '/maps/m1');
    expect(within(question).getByText(/stops working through its share link and embed codes/)).toBeInTheDocument();
    expect(calls).toEqual([]);
    await user.click(within(question).getByRole('button', { name: 'Share my maps and save' }));

    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(calls).toEqual(['groups g-1 share_maps', 'details {"title":"Hurricanes!"}']);
    expect(toast.success).toHaveBeenCalledWith('Details saved', {
      description: 'Groups saved, and 1 of your maps is now shared with them.',
    });
  });

  it('says that maps were shared when the title is refused after that', async () => {
    const { user, onOpenChange } = openDialog(STORY);
    vi.mocked(setStoryGroups).mockRejectedValueOnce(blockedBy([{ id: 'm1', name: 'Private tracks', can_share: true }]));
    vi.mocked(updateStory).mockRejectedValueOnce(new ApiError('Nope', 500));
    await user.type(screen.getByLabelText('Title'), '!');
    await addGroup(user, 'Surveyors');
    await saveDetails(user);
    await user.click(await screen.findByRole('button', { name: 'Share my maps and save' }));

    expect(await screen.findByRole('alert')).toHaveTextContent("The groups are saved. The other changes aren't saved yet.");
    expect(toast.success).toHaveBeenCalledWith('Groups saved, and 1 of your maps is now shared with them.');
    expect(onOpenChange).not.toHaveBeenCalled();
  });

  it('says the groups are not saved when the map question is cancelled', async () => {
    const { user, onOpenChange } = openDialog(STORY);
    vi.mocked(setStoryGroups).mockRejectedValue(blockedBy([{ id: 'm2', name: 'Their tracks', can_share: false }]));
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

  it('asks before Escape or X drops a sharing change', async () => {
    const { user, onOpenChange } = openDialog(RESTRICTED);
    await removeGroup(user, 'Surveyors');
    for (const leave of [
      () => user.keyboard('{Escape}'),
      () => user.click(screen.getByRole('button', { name: 'Close' })),
    ]) {
      await leave();
      const question = await screen.findByRole('alertdialog', { name: 'Close without saving who has access?' });
      expect(onOpenChange).not.toHaveBeenCalled();
      await user.click(within(question).getByRole('button', { name: 'Keep editing' }));
    }
    await user.keyboard('{Escape}');
    await user.click(await screen.findByRole('button', { name: 'Discard changes' }));
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(calls).toEqual([]);
  });

  it('stays open while a save runs, so its refusal is seen', async () => {
    const { user, onOpenChange } = openDialog(STORY);
    let refuse!: (error: Error) => void;
    vi.mocked(updateStory).mockReturnValue(new Promise((_resolve, reject) => { refuse = reject; }));
    await addGroup(user, 'Surveyors');
    await pickVisibility(user, 'Internal');
    await saveDetails(user);

    expect(screen.getByRole('button', { name: 'Cancel' })).toBeDisabled();
    await user.keyboard('{Escape}');
    await user.click(screen.getByRole('button', { name: 'Close' }));
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
    expect(onOpenChange).not.toHaveBeenCalled();

    refuse(new ApiError('Nope', 500));
    expect(await screen.findByRole('alert')).toHaveTextContent('Nope');
    expect(calls).toEqual([]);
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

    calls.length = 0;
    await removeGroup(user, 'Planners');
    await saveDetails(user);
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(calls).toEqual(['groups ']);
    expect(server.visibility).toBe('private');
  });

  it.each([
    ['shows no group', []],
    ['shows a group', [SURVEYORS]],
  ])("says the group list couldn't be checked when it %s", async (_label, groups) => {
    const { user, onOpenChange } = openDialog({ ...STORY, visibility: 'internal', groups });
    await pickVisibility(user, 'Private');
    server = { ...server, groups: [...groups, PLANNERS] };
    vi.mocked(getStoryDraft).mockRejectedValue(new ApiError('Nope', 500));
    await saveDetails(user);

    expect(await screen.findByRole('alert')).toHaveTextContent(/the list of groups couldn't be checked/);
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(toast.success).not.toHaveBeenCalled();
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
    await waitFor(() => expect(calls).toEqual(['details {"visibility":"private"}', 'groups ']));
    expect(server.visibility).toBe('private');
  });

  it('starts from the groups the server has now, not the ones the page loaded', async () => {
    const { user, onOpenChange } = openDialog(RESTRICTED, { ...STORY });
    await addGroup(user, 'Planners');
    expect(screen.queryByRole('button', { name: 'Remove Surveyors' })).not.toBeInTheDocument();
    await saveDetails(user);

    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(calls).toEqual(['groups g-2']);
  });

  it('closes without a question when the sharing is unchanged', async () => {
    const { user, onOpenChange } = openDialog(RESTRICTED);
    await user.type(screen.getByLabelText('Title'), '!');
    await user.keyboard('{Escape}');
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });
});
