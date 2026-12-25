import userEvent from '@testing-library/user-event';
import { act, render, screen, waitFor, within } from '@/test/test-utils';
import { SourceQualityTab, type SourceQualityDraftValues } from '../tabs/SourceQualityTab';
import { buildDatasetEditCapabilities } from '../hooks/use-dataset-edit-capabilities';
import { StaleEditError } from '@/lib/stale-edit-error';
import type { DatasetResponse } from '@/types/api';

vi.mock('@/hooks/use-ai-availability', () => ({
  useAIAvailability: () => ({ isAIAvailable: false }),
}));
vi.mock('@/hooks/use-ai-metadata', () => ({
  useLineageDraft: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useQualityStatementDraft: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));
const save = vi.hoisted(() => ({ mutateAsync: vi.fn() }));
vi.mock('@/components/dataset/hooks/use-dataset', () => ({
  useUpdateDataset: () => ({ mutateAsync: save.mutateAsync, isPending: false }),
}));
vi.mock('@/components/dataset/SpatialExtentCard', () => ({ SpatialExtentCard: () => null }));
vi.mock('@/components/dataset/TemporalExtentCard', () => ({ TemporalExtentCard: () => null }));
vi.mock('@/components/dataset/QualityScoreCard', () => ({ QualityScoreCard: () => null }));

const emptyDraft: SourceQualityDraftValues = {
  lineage_summary: '',
  source_url: '',
  source_organization: '',
  update_frequency: '',
  usage_constraints: '',
  access_constraints: '',
  sensitivity_classification: '',
  quality_statement: '',
  license: '',
  attribution: '',
};

// A category edit is held per dataset for the life of the page, so each test edits its own.
let datasetId = 'dataset-0';

const onDraftSave = vi.fn();

function tab(canEdit: boolean, themeCategory: string[] | null = [], license = '') {
  return (
    <SourceQualityTab
      dataset={{ id: datasetId, theme_category: themeCategory } as never}
      canEdit={canEdit}
      datasetId={datasetId}
      capabilities={buildDatasetEditCapabilities({ isEditor: canEdit })}
      draftValues={{ ...emptyDraft, license }}
      onDraftSave={onDraftSave}
      onDraftDirtyChange={vi.fn()}
    />
  );
}

function renderTab(canEdit: boolean, themeCategory: string[] = []) {
  return render(tab(canEdit, themeCategory));
}

describe('SourceQualityTab always-editable controls', () => {
  it('shows "Not set" in empty selects and no redundant pencil beside them', () => {
    renderTab(true);

    for (const name of ['Update Frequency', 'Sensitivity Classification']) {
      expect(screen.getByRole('combobox', { name })).toHaveTextContent('Not set');
    }
    for (const id of ['editable-field-shell-update-frequency', 'editable-field-shell-sensitivity']) {
      expect(screen.getByTestId(id).querySelector('[data-testid="editable-field-shell-icon"]')).toBeNull();
    }
  });

  it('summarizes theme categories and reveals the checklist only on request', async () => {
    const user = userEvent.setup();
    renderTab(true, ['boundaries']);

    expect(screen.getByTestId('theme-category-summary')).toHaveTextContent('Boundaries');
    expect(screen.queryAllByRole('checkbox')).toHaveLength(0);

    const toggle = screen.getByRole('button', { name: 'Edit categories' });
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    await user.click(toggle);

    expect(toggle).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getAllByRole('checkbox').length).toBeGreaterThan(1);
    expect(screen.getByRole('checkbox', { name: 'Boundaries' })).toBeChecked();
  });

  it('shows "Not set" and no checklist to a reader when no category is chosen', () => {
    renderTab(false);

    expect(screen.getByTestId('theme-category-summary')).toHaveTextContent('Not set');
    expect(screen.queryByRole('button', { name: 'Edit categories' })).not.toBeInTheDocument();
    expect(screen.queryAllByRole('checkbox')).toHaveLength(0);
  });
});

it.each([
  'lineage_summary', 'source_url', 'source_organization', 'quality_statement',
  'license', 'attribution', 'usage_constraints', 'access_constraints',
] as const)('reports when the %s editor opens', async (field) => {
  const onDraftStart = vi.fn();
  const { container } = render(
    <SourceQualityTab
      dataset={{ id: datasetId, theme_category: [] } as never}
      canEdit
      datasetId={datasetId}
      capabilities={buildDatasetEditCapabilities({ isEditor: true })}
      draftValues={{ ...emptyDraft, [field]: 'Stored text' }}
      onDraftSave={onDraftSave}
      onDraftDirtyChange={vi.fn()}
      onDraftStart={onDraftStart}
    />,
  );
  const editor = container.querySelector<HTMLElement>(`[data-field-anchor="${field}"]`)!;
  await userEvent.click(within(editor).getByRole('button', { name: 'Stored text' }));
  expect(onDraftStart).toHaveBeenCalledExactlyOnceWith(field);
});

describe('SourceQualityTab license', () => {
  beforeEach(() => onDraftSave.mockReset());

  it('lets an editor add a missing license where the validation link lands', async () => {
    const user = userEvent.setup();
    const { container } = renderTab(true);
    const field = container.querySelector<HTMLElement>('[data-field-anchor="license"]')!;

    await user.click(within(field).getByRole('button', { name: 'Click to add license' }));
    expect(within(field).getByRole('textbox')).toHaveFocus();
    await user.keyboard('CC-BY-4.0{Enter}');

    expect(onDraftSave).toHaveBeenCalledWith('license', 'CC-BY-4.0');
  });

  it('shows a reader the license without an editor', () => {
    const { container } = render(tab(false, [], 'ODbL-1.0'));
    const field = container.querySelector<HTMLElement>('[data-field-anchor="license"]')!;

    expect(within(field).getByText('ODbL-1.0')).toBeInTheDocument();
    expect(within(field).queryByRole('textbox')).not.toBeInTheDocument();
  });
});

describe('SourceQualityTab theme category saves', () => {
  /** One entry per request, settled by the test; the server stores whatever list arrives last. */
  const requests: Array<{ list: string[]; succeed: () => Promise<void>; fail: () => Promise<void> }> = [];
  const category = (name: string) => screen.getByRole('checkbox', { name });
  const ticked = () => screen.getAllByRole('checkbox', { checked: true }).map((box) => box.id).sort();

  async function openChecklist(themeCategory: string[] = []) {
    const user = userEvent.setup();
    const view = renderTab(true, themeCategory);
    await user.click(screen.getByRole('button', { name: 'Edit categories' }));
    return { user, ...view };
  }

  beforeEach(() => {
    datasetId = `dataset-${Number(datasetId.split('-')[1]) + 1}`;
    requests.length = 0;
    save.mutateAsync.mockReset().mockImplementation(
      ({ data }: { data: { theme_category: string[] } }) =>
        new Promise<void>((resolve, reject) => {
          requests.push({
            list: data.theme_category,
            succeed: () => act(async () => resolve()),
            fail: () => act(async () => reject(new Error('refused'))),
          });
        }),
    );
  });

  it('stores both categories when the second is ticked before the first save returns', async () => {
    const { user } = await openChecklist();

    await user.click(category('Boundaries'));
    await user.click(category('Elevation'));

    expect(ticked()).toEqual(['theme-boundaries', 'theme-elevation']);
    expect(requests.map((request) => request.list)).toEqual([['boundaries']]);
    await requests[0].succeed();
    await waitFor(() => expect(requests).toHaveLength(2));
    await requests[1].succeed();

    expect(requests[1].list).toEqual(['boundaries', 'elevation']);
    expect(requests).toHaveLength(2);
    expect(ticked()).toEqual(['theme-boundaries', 'theme-elevation']);
  });

  it('stores an untick made while its tick is still saving', async () => {
    const { user } = await openChecklist(['society']);

    await user.click(category('Oceans'));
    await user.click(category('Oceans'));
    await user.click(category('Society'));
    await requests[0].succeed();
    await waitFor(() => expect(requests).toHaveLength(2));
    await requests[1].succeed();

    expect(requests.map((request) => request.list)).toEqual([['society', 'oceans'], []]);
    for (const [request] of save.mutateAsync.mock.calls) {
      expect(request.starts).toMatchObject({ theme_category: { theme_category: ['society'] } });
    }
    expect(screen.queryAllByRole('checkbox', { checked: true })).toHaveLength(0);
  });

  it('shows what the server holds after a refused save, and saves a retry', async () => {
    const { user } = await openChecklist(['society']);

    await user.click(category('Oceans'));
    await requests[0].succeed();
    await user.click(category('Health'));
    await user.click(category('Farming'));
    await requests[1].fail();

    // The dataset prop still predates the first save, as it does until the refetch lands.
    expect(ticked()).toEqual(['theme-oceans', 'theme-society']);
    expect(requests).toHaveLength(2);

    await user.click(category('Health'));
    await requests[2].succeed();

    expect(requests[2].list).toEqual(['society', 'oceans', 'health']);
    expect(ticked()).toEqual(['theme-health', 'theme-oceans', 'theme-society']);
  });

  it("follows someone else's list after a refusal, so that the next tick can be saved", async () => {
    const { user } = await openChecklist();

    await user.click(category('Boundaries'));
    await requests[0].succeed();
    // The other person emptied the list again, so the page's own copy never changed.
    save.mutateAsync.mockRejectedValueOnce(
      new StaleEditError([{ field: 'theme_category', theirs: [] }], {} as DatasetResponse),
    );
    await user.click(category('Elevation'));
    expect(screen.queryAllByRole('checkbox', { checked: true })).toHaveLength(0);

    await user.click(category('Farming'));
    await requests[1].succeed();
    expect(requests[1].list).toEqual(['farming']);
    expect(ticked()).toEqual(['theme-farming']);
  });

  it('keeps a tick made during a save when the list from the save before it arrives', async () => {
    const { user, rerender } = await openChecklist();

    await user.click(category('Boundaries'));
    await requests[0].succeed();
    await user.click(category('Elevation'));
    rerender(tab(true, ['boundaries']));
    expect(ticked()).toEqual(['theme-boundaries', 'theme-elevation']);
    await user.click(category('Farming'));
    await requests[1].succeed();
    await waitFor(() => expect(requests).toHaveLength(3));
    await requests[2].succeed();

    expect(requests.map((request) => request.list)).toEqual([
      ['boundaries'],
      ['boundaries', 'elevation'],
      ['boundaries', 'elevation', 'farming'],
    ]);
    expect(ticked()).toEqual(['theme-boundaries', 'theme-elevation', 'theme-farming']);
  });

  it('shows a list the server sent during a save once that save is refused', async () => {
    const { user, rerender } = await openChecklist();

    await user.click(category('Boundaries'));
    await requests[0].succeed();
    await user.click(category('Elevation'));
    rerender(tab(true, ['boundaries', 'health']));
    await requests[1].fail();

    expect(ticked()).toEqual(['theme-boundaries', 'theme-health']);
  });

  describe('when the tab is left and reopened while a save is out', () => {
    /** The cached dataset, here one with no list yet, is the same object for both mounts until a refetch lands. */
    async function reopenAfterTicking(name: string) {
      const user = userEvent.setup();
      const sameTab = tab(true, null);
      const first = render(sameTab);
      await user.click(screen.getByRole('button', { name: 'Edit categories' }));
      await user.click(category(name));
      first.unmount();
      render(sameTab);
      await user.click(screen.getByRole('button', { name: 'Edit categories' }));
      return user;
    }

    it('shows the tick being saved and stores the next one with it', async () => {
      const user = await reopenAfterTicking('Boundaries');

      expect(ticked()).toEqual(['theme-boundaries']);
      await user.click(category('Elevation'));
      expect(requests).toHaveLength(1);
      await requests[0].succeed();
      await waitFor(() => expect(requests).toHaveLength(2));
      await requests[1].succeed();

      expect(requests.map((request) => request.list)).toEqual([['boundaries'], ['boundaries', 'elevation']]);
      expect(ticked()).toEqual(['theme-boundaries', 'theme-elevation']);
    });

    it('shows what the server holds after a refused save', async () => {
      const user = await reopenAfterTicking('Boundaries');

      await user.click(category('Elevation'));
      await requests[0].succeed();
      await waitFor(() => expect(requests).toHaveLength(2));
      await requests[1].fail();

      expect(ticked()).toEqual(['theme-boundaries']);
      await user.click(category('Elevation'));
      expect(requests[2].list).toEqual(['boundaries', 'elevation']);
    });
  });

  it('follows a list the server sends after the saves are done', async () => {
    const { user, rerender } = await openChecklist();

    await user.click(category('Boundaries'));
    await requests[0].succeed();
    rerender(tab(true, ['boundaries', 'farming']));

    expect(ticked()).toEqual(['theme-boundaries', 'theme-farming']);
    await user.click(category('Boundaries'));
    expect(requests[1].list).toEqual(['farming']);
  });
});
