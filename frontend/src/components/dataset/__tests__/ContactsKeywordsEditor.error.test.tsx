// ContactsEditor / KeywordsEditor previously collapsed a fetch error
// into the empty 'noContacts'/'noKeywords' state (data?.contacts ?? []), which
// silently mislead the editor into thinking the record has none and re-adding
// duplicates. They must now render a distinct error + retry state.
import { render, screen, waitFor } from '@/test/test-utils';
import { ContactsEditor } from '../ContactsEditor';
import { KeywordsEditor } from '../KeywordsEditor';
import userEvent from '@testing-library/user-event';
import { toast } from 'sonner';
import { ApiError } from '@/api/client';
import { createContact, createKeyword, listContacts, listKeywords } from '@/api/records';
import { translateApiErrorDetail } from '@/lib/error-map';

vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

vi.mock('@/api/records', () => ({
  listContacts: vi.fn(),
  createContact: vi.fn(),
  deleteContact: vi.fn(),
  listKeywords: vi.fn(),
  createKeyword: vi.fn(),
  deleteKeyword: vi.fn(),
}));

describe('ContactsEditor error state (GAP-034)', () => {
  afterEach(() => vi.restoreAllMocks());

  it('renders a distinct error + retry state on fetch failure (not the empty state)', async () => {
    vi.mocked(listContacts).mockRejectedValue(new Error('Network error'));
    render(<ContactsEditor recordId="rec-1" canEdit />);

    await waitFor(() => {
      expect(screen.getByText('Failed to load contacts.')).toBeInTheDocument();
    });
    // The misleading empty-state copy must NOT be shown on error.
    expect(screen.queryByText('No contacts added yet.')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Retry' })).toBeInTheDocument();
    expect(screen.getByRole('alert')).toBeInTheDocument();
  });

  it('shows the empty state (not the error) on a successful empty fetch', async () => {
    vi.mocked(listContacts).mockResolvedValue({ contacts: [] } as never);
    render(<ContactsEditor recordId="rec-1" canEdit />);

    await waitFor(() => {
      expect(screen.getByText('No contacts added yet.')).toBeInTheDocument();
    });
    expect(screen.queryByText('Failed to load contacts.')).not.toBeInTheDocument();
  });
});

describe('KeywordsEditor error state (GAP-034)', () => {
  afterEach(() => vi.restoreAllMocks());

  it('renders a distinct error + retry state on fetch failure (not the empty state)', async () => {
    vi.mocked(listKeywords).mockRejectedValue(new Error('Network error'));
    render(<KeywordsEditor recordId="rec-1" canEdit={false} />);

    await waitFor(() => {
      expect(screen.getByText('Failed to load keywords.')).toBeInTheDocument();
    });
    expect(screen.queryByText('No keywords added yet.')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Retry' })).toBeInTheDocument();
    expect(screen.getByRole('alert')).toBeInTheDocument();
  });
});

describe('ContactsEditor and KeywordsEditor remove controls', () => {
  afterEach(() => vi.restoreAllMocks());

  it('names each remove button after the item it removes', async () => {
    vi.mocked(listContacts).mockResolvedValue({
      contacts: [{ id: 'c-1', record_id: 'rec-1', role: 'author', name: 'Ada Lovelace' }],
    } as never);
    vi.mocked(listKeywords).mockResolvedValue({
      keywords: [{ id: 'k-1', record_id: 'rec-1', keyword: 'riverine', inherited: false }],
    } as never);
    render(
      <>
        <ContactsEditor recordId="rec-1" canEdit />
        <KeywordsEditor recordId="rec-1" canEdit />
      </>,
    );

    expect(await screen.findByRole('button', { name: 'Remove contact Ada Lovelace' })).toBeInTheDocument();
    expect(await screen.findByRole('button', { name: 'Remove keyword riverine' })).toBeInTheDocument();
  });
});

describe('a refused contact or keyword', () => {
  beforeEach(() => vi.mocked(toast.error).mockClear());

  it('gives one message with the reason for a duplicate keyword', async () => {
    const detail = 'Duplicate keyword for this record';
    vi.mocked(listKeywords).mockResolvedValue({ keywords: [] } as never);
    vi.mocked(createKeyword).mockRejectedValue(new ApiError(translateApiErrorDetail(detail, 409), 409, detail));
    render(<KeywordsEditor recordId="rec-1" canEdit />);

    await userEvent.type(await screen.findByRole('textbox'), 'parks{Enter}');

    await waitFor(() => expect(toast.error).toHaveBeenCalled());
    expect(toast.error).toHaveBeenCalledExactlyOnceWith(
      'Failed to add keyword: This dataset already has that keyword.',
    );
  });

  it('gives one message for a contact', async () => {
    vi.mocked(listContacts).mockResolvedValue({ contacts: [] } as never);
    vi.mocked(createContact).mockRejectedValue(new ApiError('Refused.', 400));
    render(<ContactsEditor recordId="rec-1" canEdit />);

    await userEvent.click(await screen.findByRole('button', { name: 'Add Contact' }));
    await userEvent.type(screen.getByPlaceholderText('Name'), 'Jane');
    await userEvent.click(screen.getByRole('button', { name: 'Add Contact' }));

    await waitFor(() => expect(toast.error).toHaveBeenCalled());
    expect(toast.error).toHaveBeenCalledExactlyOnceWith('Failed to add contact: Refused.');
  });
});
