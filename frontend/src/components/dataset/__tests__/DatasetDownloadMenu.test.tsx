import userEvent from '@testing-library/user-event';
import { toast } from 'sonner';
import { act, render, screen, waitFor } from '@/test/test-utils';
import { downloadExport } from '@/api/datasets';
import { DatasetDownloadMenu } from '@/components/dataset/DatasetDownloadMenu';

vi.mock('@/api/datasets', () => ({ downloadExport: vi.fn() }));
vi.mock('sonner', () => ({ toast: { error: vi.fn() } }));

async function chooseGeoJson() {
  const user = userEvent.setup();
  const view = render(<DatasetDownloadMenu datasetId="ds-1" datasetName="Parks" geometryType="Polygon" />);
  await user.click(screen.getByRole('button', { name: 'Download' }));
  await user.click(await screen.findByRole('menuitem', { name: 'GeoJSON' }));
  return { user, rerender: view.rerender };
}

describe('DatasetDownloadMenu', () => {
  beforeEach(() => vi.clearAllMocks());

  it('saves the export under the dataset title', async () => {
    vi.mocked(downloadExport).mockResolvedValue(undefined);
    await chooseGeoJson();

    expect(downloadExport).toHaveBeenCalledWith(
      'ds-1', 'geojson', 'Parks.geojson', expect.any(AbortSignal), expect.any(Function),
    );
  });

  it('explains Shapefile limits before a keyboard user chooses the format', async () => {
    vi.mocked(downloadExport).mockResolvedValue(undefined);
    const user = userEvent.setup();
    render(<DatasetDownloadMenu datasetId="ds-1" datasetName="Parks" geometryType="Polygon" />);
    screen.getByRole('button', { name: 'Download' }).focus();
    await user.keyboard('{Enter}');
    const item = await screen.findByRole('menuitem', { name: 'Shapefile' });

    expect(item).toHaveAccessibleName(item.textContent ?? '');
    expect(item).toHaveAccessibleDescription(/field names and text/i);
    expect(screen.getByText(/field names and text/i)).toBeVisible();
    expect(screen.getByRole('menuitem', { name: 'GeoPackage' })).not.toHaveAccessibleDescription();
    expect(downloadExport).not.toHaveBeenCalled();

    await user.keyboard('{ArrowDown}{ArrowDown}');
    expect(item).toHaveFocus();
    await user.keyboard('{Enter}');
    expect(downloadExport).toHaveBeenCalledWith(
      'ds-1', 'shp', 'Parks.zip', expect.any(AbortSignal), expect.any(Function),
    );
  });

  it('blocks repeat downloads until a transfer completes or is cancelled', async () => {
    vi.mocked(downloadExport).mockImplementationOnce((_id, _format, _name, signal) =>
      new Promise<void>((_, reject) => {
        signal?.addEventListener('abort', () => reject(signal.reason));
      }),
    );
    await chooseGeoJson();
    const user = userEvent.setup();
    const trigger = screen.getByTestId('dataset-header-download');
    expect(trigger).toBeDisabled();
    expect(screen.getByRole('status')).toHaveTextContent('Downloading');
    await user.click(trigger);
    expect(downloadExport).toHaveBeenCalledTimes(1);
    await user.click(screen.getByRole('button', { name: 'Cancel download' }));
    await waitFor(() => expect(trigger).toBeEnabled());
    expect(screen.getByRole('status')).toBeEmptyDOMElement();
    expect(toast.error).not.toHaveBeenCalled();
  });

  it('removes Cancel before committing the file and keeps the trigger disabled until saved', async () => {
    let commit!: () => void;
    let finish!: () => void;
    vi.mocked(downloadExport).mockImplementationOnce((_id, _format, _name, _signal, onCommit) =>
      new Promise<void>((resolve) => {
        commit = () => onCommit?.();
        finish = resolve;
      }),
    );
    await chooseGeoJson();
    const trigger = screen.getByTestId('dataset-header-download');
    const cancel = screen.getByRole('button', { name: 'Cancel download' });
    cancel.focus();
    act(() => {
      commit();
      expect(cancel).not.toBeInTheDocument();
    });
    expect(trigger).toBeDisabled();
    expect(screen.getByRole('status')).toHaveTextContent('Saving file');
    await act(async () => finish());
    expect(trigger).toBeEnabled();
    expect(trigger).not.toHaveFocus();
  });

  it.each(['same dataset', 'changed dataset', 'moved focus'])('handles focus after keyboard cancellation (%s)', async (scenario) => {
    let settle!: () => void;
    vi.mocked(downloadExport).mockImplementationOnce((_id, _format, _name, signal) =>
      new Promise<void>((_, reject) => {
        signal?.addEventListener('abort', () => { settle = () => reject(signal.reason); });
      }),
    );
    const { user, rerender } = await chooseGeoJson();
    const cancel = screen.getByRole('button', { name: 'Cancel download' });
    cancel.focus();
    await user.keyboard('{Enter}');
    expect(cancel).toHaveFocus();
    if (scenario === 'changed dataset') {
      rerender(<DatasetDownloadMenu datasetId="ds-2" datasetName="Rivers" />);
    } else if (scenario === 'moved focus') {
      await user.tab();
    }
    await act(async () => settle());
    const trigger = screen.getByTestId('dataset-header-download');
    expect(trigger).toBeEnabled();
    if (scenario === 'same dataset') expect(trigger).toHaveFocus();
    else expect(trigger).not.toHaveFocus();
  });

  it('shows the API error message when the export fails', async () => {
    vi.mocked(downloadExport).mockRejectedValue(new Error('You do not have access to export this dataset.'));
    await chooseGeoJson();

    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith('You do not have access to export this dataset.'),
    );
    expect(screen.getByTestId('dataset-header-download')).toBeEnabled();
  });

  it('falls back to a generic message for a non-Error failure', async () => {
    vi.mocked(downloadExport).mockRejectedValue('boom');
    await chooseGeoJson();

    await waitFor(() => expect(toast.error).toHaveBeenCalledWith('Export failed'));
  });
});
