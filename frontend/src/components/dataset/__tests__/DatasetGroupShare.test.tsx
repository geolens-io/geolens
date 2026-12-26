import { act, render, renderHook, screen, waitFor } from '@/test/test-utils';
import userEvent from '@testing-library/user-event';
import { toast } from 'sonner';
import { getDataset, setDatasetGroups, updateDataset } from '@/api/datasets';
import { useDataset, useUpdateDataset } from '@/components/dataset/hooks/use-dataset';
import { listMyGroups } from '@/api/groups';
import { ApiError } from '@/api/client';
import { translateApiErrorDetail } from '@/lib/error-map';
import { DatasetGroupShare } from '../DatasetGroupShare';

vi.mock('@/api/datasets', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/datasets')>()),
  getDataset: vi.fn(),
  setDatasetGroups: vi.fn(),
  updateDataset: vi.fn(),
}));
vi.mock('@/api/groups', () => ({ listMyGroups: vi.fn() }));
vi.mock('sonner', () => ({ toast: { warning: vi.fn() } }));
const groupAdmin = vi.hoisted(() => ({ value: false }));
vi.mock('@/hooks/use-admin-groups', () => ({ useGroupAdmin: () => groupAdmin.value }));

const mockSet = vi.mocked(setDatasetGroups);
const mockMine = vi.mocked(listMyGroups);

const SURVEYORS = { id: 'g-1', name: 'Surveyors' };
const PLANNERS = { id: 'g-2', name: 'Planners' };

function setup(props: { visibility?: string; groups?: { id: string; name: string }[] } = {}) {
  const user = userEvent.setup();
  render(
    <DatasetGroupShare
      datasetId="ds-1"
      visibility={props.visibility ?? 'private'}
      groups={props.groups ?? []}
    />,
  );
  return user;
}

async function pick(user: ReturnType<typeof userEvent.setup>, name: string) {
  const input = await screen.findByRole('combobox', { name: 'Add a group' });
  await user.type(input, name);
  await user.click(await screen.findByRole('option', { name }));
}

describe('DatasetGroupShare', () => {
  beforeEach(() => {
    mockSet.mockReset();
    mockMine.mockReset();
    mockMine.mockResolvedValue([SURVEYORS, PLANNERS]);
    groupAdmin.value = false;
  });

  it('keeps out a group an admin removed while the page was open', async () => {
    let held = [SURVEYORS];
    vi.mocked(getDataset).mockImplementation(async () =>
      ({ id: 'ds-1', visibility: held.length ? 'restricted' : 'private', groups: held }) as never);
    mockSet.mockImplementation(async (_id, ids, expected) => {
      if (held.map((g) => g.id).join() !== expected.join()) {
        throw new ApiError('Conflict', 409, { code: 'stale_write' });
      }
      held = [SURVEYORS, PLANNERS].filter((g) => ids.includes(g.id));
      return { visibility: held.length ? 'restricted' : 'private', groups: held };
    });
    function Page() {
      const { data } = useDataset('ds-1');
      return data ? <DatasetGroupShare datasetId="ds-1" visibility={data.visibility} groups={data.groups ?? []} /> : null;
    }
    const user = userEvent.setup();
    render(<Page />);
    await pick(user, 'Planners');
    held = [];
    await user.click(screen.getByRole('button', { name: 'Save groups' }));

    expect(await screen.findByRole('alert')).toHaveTextContent(/The groups or the visibility changed in the meantime/);
    expect(held).toEqual([]);
    // The server's list, with the person's own addition still in it.
    expect(screen.queryByRole('button', { name: 'Remove Surveyors' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Remove Planners' })).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Save groups' }));
    await waitFor(() => expect(held).toEqual([PLANNERS]));
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('does not reopen a dataset an admin made private while the page was open', async () => {
    let now = 'restricted';
    vi.mocked(getDataset).mockImplementation(async () =>
      ({ id: 'ds-1', visibility: now, groups: [SURVEYORS] }) as never);
    mockSet.mockImplementation(async (_id, _ids, _expected, visibility) => {
      if (visibility !== now) throw new ApiError('Conflict', 409, { code: 'stale_write' });
      now = 'restricted';
      return { visibility: now, groups: [SURVEYORS, PLANNERS] };
    });
    function Page() {
      const { data } = useDataset('ds-1');
      return data ? <DatasetGroupShare datasetId="ds-1" visibility={data.visibility} groups={data.groups ?? []} /> : null;
    }
    const user = userEvent.setup();
    render(<Page />);
    await pick(user, 'Planners');
    now = 'private';
    await user.click(screen.getByRole('button', { name: 'Save groups' }));

    expect(await screen.findByRole('alert')).toHaveTextContent(/The groups or the visibility changed in the meantime/);
    expect(now).toBe('private');
    expect(screen.getByText(/Saving makes this dataset Restricted/)).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Remove Planners' }));
    expect(screen.getByText(/This dataset is Private, so these groups can't open it/)).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Share with these groups again' }));
    await waitFor(() => expect(now).toBe('restricted'));
  });

  it('shows a visibility the person just saved before the dataset is read again', async () => {
    vi.mocked(getDataset)
      .mockResolvedValueOnce({ id: 'ds-1', visibility: 'restricted', groups: [SURVEYORS] } as never)
      .mockReturnValue(new Promise(() => {}));
    vi.mocked(updateDataset).mockResolvedValue({ id: 'ds-1', visibility: 'private' } as never);
    const { result } = renderHook(() => ({ dataset: useDataset('ds-1'), update: useUpdateDataset('ds-1') }));
    await waitFor(() => expect(result.current.dataset.data?.visibility).toBe('restricted'));

    await act(() => result.current.update.mutateAsync({ datasetId: 'ds-1', data: { visibility: 'private' } }));

    await waitFor(() => expect(result.current.dataset.data?.visibility).toBe('private'));
  });

  it('says that the groups of a private dataset are shut out, and shares it again in one click', async () => {
    mockSet.mockResolvedValue({ visibility: 'restricted', groups: [SURVEYORS] });
    const user = setup({ visibility: 'private', groups: [SURVEYORS] });

    expect(await screen.findByText(/This dataset is Private, so these groups can't open it/)).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Share with these groups again' }));

    await waitFor(() => expect(mockSet).toHaveBeenCalledWith('ds-1', ['g-1'], ['g-1'], 'private'));
    expect(await screen.findByText('Groups saved. This dataset is now Restricted.')).toBeInTheDocument();
  });

  it('names the chosen-groups list after the dataset', async () => {
    setup({ visibility: 'restricted', groups: [SURVEYORS] });
    expect(await screen.findByRole('list', { name: 'Groups this dataset is shared with' })).toBeInTheDocument();
  });

  it('shares a private dataset with the picked group and reports it restricted', async () => {
    mockSet.mockResolvedValue({ visibility: 'restricted', groups: [SURVEYORS] });
    const user = setup();
    await pick(user, 'Surveyors');

    expect(
      screen.getByText(/Saving makes this dataset Restricted/),
    ).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Save groups' }));

    await waitFor(() => expect(mockSet).toHaveBeenCalledWith('ds-1', ['g-1'], [], 'private'));
    expect(await screen.findByText('Groups saved. This dataset is now Restricted.')).toBeInTheDocument();
    expect(screen.getByRole('combobox', { name: 'Add a group' })).toHaveFocus();
  });

  it('shows the inherited-keyword warning the save returns', async () => {
    const warning = 'Inherited keywords are now visible to people who cannot read the source.';
    mockSet.mockResolvedValue({ visibility: 'restricted', groups: [SURVEYORS], metadata_warnings: [warning] });
    const user = setup();
    await pick(user, 'Surveyors');
    await user.click(screen.getByRole('button', { name: 'Save groups' }));

    await waitFor(() => expect(toast.warning).toHaveBeenCalledWith(warning));
  });

  it('unshares with an empty list and says the dataset becomes private', async () => {
    mockSet.mockResolvedValue({ visibility: 'private', groups: [] });
    const user = setup({ visibility: 'restricted', groups: [SURVEYORS] });

    await user.click(await screen.findByRole('button', { name: 'Remove Surveyors' }));
    expect(screen.getByText(/The dataset becomes Private/)).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Save groups' }));

    await waitFor(() => expect(mockSet).toHaveBeenCalledWith('ds-1', [], ['g-1'], 'restricted'));
    expect(await screen.findByText('Groups saved. This dataset is now Private.')).toBeInTheDocument();
  });

  it('keeps the audience on an internal dataset and says so before saving', async () => {
    const user = setup({ visibility: 'internal' });
    await pick(user, 'Planners');
    expect(
      screen.getByText(/This dataset is Internal, so saving does not change who can open it/),
    ).toBeInTheDocument();
  });

  it('lists only groups not already picked', async () => {
    const user = setup({ groups: [SURVEYORS] });
    const input = await screen.findByRole('combobox', { name: 'Add a group' });
    await user.click(input);
    await user.keyboard('{ArrowDown}');
    expect(screen.getAllByRole('option').map((o) => o.textContent)).toEqual(['Planners']);
  });

  it.each([
    [
      '403',
      'You can share a dataset only with groups you belong to.',
      'Could not save groups: You can share only with groups you belong to.',
    ],
    [
      '422',
      'Cannot restrict visibility: dataset is used in shared maps: Parks map',
      /Could not save groups: .*Parks map/,
    ],
  ])('shows the %s reason, marks nothing saved and keeps the save available', async (status, detail, message) => {
    mockSet.mockRejectedValue(new ApiError(translateApiErrorDetail(detail, Number(status)), Number(status)));
    const user = setup();
    await pick(user, 'Surveyors');
    await user.click(screen.getByRole('button', { name: 'Save groups' }));

    expect(await screen.findByRole('alert')).toHaveTextContent(message);
    expect(screen.queryByText(/Groups saved/)).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Save groups' })).toBeEnabled();
  });

  it('keeps Save disabled until the list changes', async () => {
    setup({ visibility: 'restricted', groups: [SURVEYORS] });
    expect(await screen.findByRole('button', { name: 'Save groups' })).toBeDisabled();
  });

  it('tells someone who cannot manage groups that an administrator adds them', async () => {
    mockMine.mockResolvedValue([]);
    setup();
    expect(await screen.findByText(/You aren't in any groups/)).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: /Create one/ })).not.toBeInTheDocument();
  });

  it('points a group manager at Admin > Groups instead', async () => {
    mockMine.mockResolvedValue([]);
    groupAdmin.value = true;
    setup();
    const link = await screen.findByRole('link', { name: 'Create one under Admin > Groups.' });
    expect(link).toHaveAttribute('href', '/admin/groups');
    expect(screen.queryByText(/You aren't in any groups/)).not.toBeInTheDocument();
  });
});
