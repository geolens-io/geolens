import { render, screen } from '@/test/test-utils';
import { apiFetch } from '@/api/client';
import { ContactsEditor } from '../ContactsEditor';
import { DistributionsList } from '../DistributionsList';
import { KeywordsEditor } from '../KeywordsEditor';

vi.mock('@/api/client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/client')>()),
  apiFetch: vi.fn(),
}));
vi.mock('@/hooks/use-settings', () => ({ useTileConfig: () => ({ data: undefined }) }));

const contacts = [{ id: 'c-1', role: 'author', name: 'Ada' }];
const keywords = [{ id: 'k-1', keyword: 'rivers', inherited: false }];
const distributions = [
  { id: 'd-1', distribution_type: 'webApp', format: 'html', url: 'https://example.com', title: 'Viewer' },
];

describe.each([
  ['contacts', { contacts }, <ContactsEditor key="c" recordId="rec-1" canEdit />, 'Ada'],
  ['keywords', { keywords }, <KeywordsEditor key="k" recordId="rec-1" canEdit />, 'rivers'],
  ['distributions', { distributions }, <DistributionsList key="d" recordId="rec-1" />, 'Viewer'],
])('%s list total', (path, list, element, entry) => {
  it('asks for the most the route returns and says when entries are left out', async () => {
    vi.mocked(apiFetch).mockReset().mockResolvedValue({ ...list, total: 1612 });
    render(element);

    expect(await screen.findByText('Showing 1 of 1,612')).toBeInTheDocument();
    expect(apiFetch).toHaveBeenCalledWith(`/records/rec-1/${path}/?limit=500`);
  });

  it('says nothing about a complete list', async () => {
    vi.mocked(apiFetch).mockReset().mockResolvedValue({ ...list, total: 1 });
    render(element);

    expect(await screen.findByText(entry)).toBeInTheDocument();
    expect(screen.queryByText(/^Showing/)).not.toBeInTheDocument();
  });
});
