import userEvent from '@testing-library/user-event';
import { toast } from 'sonner';
import { render, screen, waitFor } from '@/test/test-utils';
import { downloadExport } from '@/api/datasets';
import { DatasetDownloadMenu } from '@/components/dataset/DatasetDownloadMenu';

vi.mock('@/api/datasets', () => ({ downloadExport: vi.fn() }));
vi.mock('sonner', () => ({ toast: { error: vi.fn() } }));

async function chooseGeoJson() {
  const user = userEvent.setup();
  render(<DatasetDownloadMenu datasetId="ds-1" datasetName="Parks" geometryType="Polygon" />);
  await user.click(screen.getByRole('button', { name: 'Download' }));
  await user.click(await screen.findByRole('menuitem', { name: 'GeoJSON' }));
}

describe('DatasetDownloadMenu', () => {
  beforeEach(() => vi.clearAllMocks());

  it('saves the export under the dataset title', async () => {
    vi.mocked(downloadExport).mockResolvedValue(undefined);
    await chooseGeoJson();

    expect(downloadExport).toHaveBeenCalledWith('ds-1', 'geojson', 'Parks.geojson', expect.any(AbortSignal));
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
