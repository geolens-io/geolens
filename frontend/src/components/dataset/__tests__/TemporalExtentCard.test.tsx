import { toast } from 'sonner';
import { act, render, screen, fireEvent, waitFor } from '@/test/test-utils';
import { TemporalExtentCard } from '@/components/dataset/TemporalExtentCard';
import { ApiError } from '@/api/client';
import { buildDatasetEditCapabilities } from '@/components/dataset/hooks/use-dataset-edit-capabilities';

const mutateAsync = vi.hoisted(() => vi.fn());
vi.mock('@/components/dataset/hooks/use-dataset', () => ({
  useUpdateDataset: () => ({ mutateAsync }),
}));

function renderCard() {
  return render(
    <TemporalExtentCard
      datasetId="ds-1"
      dataVintageStart="1950-01-01"
      dataVintageEnd={null}
      capabilities={buildDatasetEditCapabilities({ isEditor: true })}
    />,
  );
}

describe('TemporalExtentCard editing', () => {
  beforeEach(() => {
    mutateAsync.mockReset().mockResolvedValue(undefined);
  });

  it('edits the raw ISO date and saves an ISO date', async () => {
    renderCard();
    fireEvent.click(screen.getByText('Jan 1, 1950'));
    const input = screen.getByDisplayValue('1950-01-01') as HTMLInputElement;
    expect(input.type).toBe('date');
    fireEvent.change(input, { target: { value: '1950-01-02' } });
    fireEvent.keyDown(input, { key: 'Enter' });
    await waitFor(() =>
      expect(mutateAsync).toHaveBeenCalledWith(expect.objectContaining({
        datasetId: 'ds-1',
        data: { data_vintage_start: '1950-01-02' },
      })),
    );
  });

  it('clears the date by sending null', async () => {
    renderCard();
    fireEvent.click(screen.getByText('Jan 1, 1950'));
    const input = screen.getByDisplayValue('1950-01-01');
    fireEvent.change(input, { target: { value: '' } });
    fireEvent.keyDown(input, { key: 'Enter' });
    await waitFor(() =>
      expect(mutateAsync).toHaveBeenCalledWith(expect.objectContaining({
        datasetId: 'ds-1',
        data: { data_vintage_start: null },
      })),
    );
  });

  it('does not clear the stored date when the date input is left half-edited', async () => {
    renderCard();
    fireEvent.click(screen.getByText('Jan 1, 1950'));
    const input = screen.getByDisplayValue('1950-01-01') as HTMLInputElement;
    Object.defineProperty(input, 'validity', { value: { badInput: true } });
    fireEvent.change(input, { target: { value: '' } });
    fireEvent.keyDown(input, { key: 'Enter' });
    await waitFor(() => expect(screen.getByText('Jan 1, 1950')).toBeInTheDocument());
    expect(mutateAsync).not.toHaveBeenCalled();
  });

  describe('when the server refuses the range', () => {
    const sentence = 'The end date must be on or after the start date.';

    async function refuse() {
      mutateAsync.mockRejectedValueOnce(new ApiError(sentence, 422));
      renderCard();
      fireEvent.click(screen.getByText('Jan 1, 1950'));
      const input = screen.getByDisplayValue('1950-01-01');
      fireEvent.change(input, { target: { value: '2022-01-01' } });
      fireEvent.keyDown(input, { key: 'Enter' });
      expect(await screen.findByRole('alert')).toHaveTextContent(sentence);
      return input;
    }

    it('keeps the typed date in the open editor, which a second save can store', async () => {
      const input = await refuse();
      expect(input).toHaveValue('2022-01-01');
      expect(input).toHaveFocus();
      expect(input).toHaveAccessibleDescription(sentence);

      fireEvent.keyDown(input, { key: 'Enter' });
      await waitFor(() => expect(screen.queryByDisplayValue('2022-01-01')).not.toBeInTheDocument());
      expect(mutateAsync).toHaveBeenCalledTimes(2);
      expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    });

    it('drops the sentence when the date is changed or the edit is cancelled', async () => {
      const input = await refuse();
      fireEvent.change(input, { target: { value: '1949-01-01' } });
      expect(screen.queryByRole('alert')).not.toBeInTheDocument();

      fireEvent.keyDown(input, { key: 'Escape' });
      expect(screen.getByText('Jan 1, 1950')).toBeInTheDocument();
    });
  });

  describe('when the refusal arrives late', () => {
    const sentence = 'The end date must be on or after the start date.';

    /** Leaves the field with a new date and returns the pending save's refusal. */
    function leaveField() {
      let refuse!: () => void;
      mutateAsync.mockReturnValueOnce(new Promise((_, reject) => {
        refuse = () => reject(new ApiError(sentence, 422));
      }));
      const { unmount } = renderCard();
      fireEvent.click(screen.getByText('Jan 1, 1950'));
      const input = screen.getByDisplayValue('1950-01-01');
      fireEvent.change(input, { target: { value: '2022-01-01' } });
      fireEvent.blur(input);
      return { input, unmount, refuse: () => act(async () => refuse()) };
    }

    it('shows the sentence in a toast once the editor is gone', async () => {
      const error = vi.spyOn(toast, 'error');
      const { unmount, refuse } = leaveField();
      unmount();
      await refuse();
      expect(error).toHaveBeenCalledExactlyOnceWith(sentence);
      error.mockRestore();
    });

    it('does not blame a date typed since the save was sent', async () => {
      const { input, refuse } = leaveField();
      fireEvent.change(input, { target: { value: '1949-01-01' } });
      await refuse();
      expect(input).toHaveValue('1949-01-01');
      expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    });
  });

  it('closes the editor when the save fails for another reason', async () => {
    mutateAsync.mockRejectedValueOnce(new ApiError('Service unavailable', 503));
    renderCard();
    fireEvent.click(screen.getByText('Jan 1, 1950'));
    const input = screen.getByDisplayValue('1950-01-01');
    fireEvent.change(input, { target: { value: '1950-01-02' } });
    fireEvent.keyDown(input, { key: 'Enter' });
    await waitFor(() => expect(screen.getByText('Jan 1, 1950')).toBeInTheDocument());
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });
});
