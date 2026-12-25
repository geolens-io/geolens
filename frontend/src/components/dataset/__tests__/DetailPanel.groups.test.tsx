import { useState } from 'react';
import userEvent from '@testing-library/user-event';
import { render, screen } from '@/test/test-utils';
import { listMyGroups } from '@/api/groups';
import { buildDatasetEditCapabilities } from '@/components/dataset/hooks/use-dataset-edit-capabilities';
import type { DatasetResponse } from '@/types/api';
import { DetailPanel } from '../panels/DetailPanel';

vi.mock('@/api/groups', () => ({ listMyGroups: vi.fn() }));
vi.mock('@/components/dataset/tabs/OverviewTab', () => ({ OverviewTab: () => null }));
vi.mock('@/components/dataset/tabs/MetadataTab', () => ({ MetadataTab: () => null }));
vi.mock('@/components/dataset/SourcePanel', () => ({ SourcePanel: () => null }));

const DATASET = {
  id: 'ds-1',
  record_id: null,
  title: 'Parcels',
  record_type: 'raster_dataset',
  visibility: 'restricted',
  record_status: 'published',
  groups: [{ id: 'g-1', name: 'Surveyors' }],
} as unknown as DatasetResponse;

function Page({ onDirty }: { onDirty: (dirty: boolean) => void }) {
  const [tab, setTab] = useState('access');
  return (
    <DetailPanel
      dataset={DATASET}
      canEdit
      canManageKeys={false}
      capabilities={buildDatasetEditCapabilities({ isEditor: true })}
      activeTab={tab}
      onTabChange={setTab}
      onTableDirtyChange={onDirty}
      resolveDraftValue={() => ''}
      stagePendingDraft={vi.fn()}
      handleDraftDirtyChange={vi.fn()}
      onNavigateToValidationField={vi.fn()}
      refreshWatch={{ latestRun: undefined, isBusy: false, trackDispatchedRun: vi.fn() }}
    />
  );
}

it('keeps an unsaved group change across tabs and reports it to the page', async () => {
  vi.mocked(listMyGroups).mockResolvedValue([]);
  const onDirty = vi.fn();
  const user = userEvent.setup();
  render(<Page onDirty={onDirty} />);

  await user.click(await screen.findByRole('button', { name: 'Remove Surveyors' }));
  expect(onDirty).toHaveBeenLastCalledWith(true);
  await user.click(screen.getByRole('tab', { name: 'Overview' }));
  await user.click(screen.getByRole('tab', { name: 'Access' }));

  expect(screen.getByText('Not shared with any group.')).toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Save groups' })).toBeEnabled();
});
