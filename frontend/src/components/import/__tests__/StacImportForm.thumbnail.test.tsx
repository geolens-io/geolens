import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router';
import { TooltipProvider } from '@/components/ui/tooltip';
import type { ReactNode } from 'react';
import { StacImportForm } from '../StacImportForm';
import type { StacItemSummary } from '@/types/api';

const mockConnectStac = vi.fn();
const mockFetchStacCollections = vi.fn();
const mockSearchStacItems = vi.fn();

vi.mock('@/api/stac', () => ({
  connectStac: (...args: unknown[]) => mockConnectStac(...args),
  fetchStacCollections: (...args: unknown[]) => mockFetchStacCollections(...args),
  searchStacItems: (...args: unknown[]) => mockSearchStacItems(...args),
  importStacItems: vi.fn(),
}));

vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string) => key,
    i18n: { language: 'en' },
  }),
}));

function Wrapper({ children }: { children: ReactNode }) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return (
    <QueryClientProvider client={qc}>
      <TooltipProvider>
        <MemoryRouter>{children}</MemoryRouter>
      </TooltipProvider>
    </QueryClientProvider>
  );
}

function makeItem(id: string, overrides: Partial<StacItemSummary> = {}): StacItemSummary {
  return {
    id,
    collection: 'test-col',
    item_href: null,
    title: id,
    bbox: null,
    datetime: null,
    datetime_start: null,
    datetime_end: null,
    epsg: null,
    gsd: null,
    cloud_cover: null,
    data_asset_href: 'https://example.com/data.tif',
    data_asset_type: 'image/tiff',
    data_asset_key: 'data',
    data_asset_size_bytes: null,
    data_asset_import_refusal: null,
    thumbnail_href: null,
    asset_count: 1,
    ...overrides,
  };
}

async function driveToItemsStep(firstPage: unknown, conformsTo: string[] = []) {
  const user = userEvent.setup();
  mockConnectStac.mockResolvedValue({
    id: 'cat',
    title: 'Catalog',
    description: '',
    stac_version: '1.0.0',
    conforms_to: conformsTo,
    url: 'https://example.com/stac',
  });
  mockFetchStacCollections.mockResolvedValue({
    collections: [
      {
        id: 'test-col',
        title: 'Test Collection',
        description: '',
        license: null,
        keywords: [],
        bbox: null,
        temporal_start: null,
        temporal_end: null,
        item_count: null,
      },
    ],
  });
  mockSearchStacItems.mockResolvedValueOnce(firstPage);

  render(
    <Wrapper>
      <StacImportForm />
    </Wrapper>,
  );
  await user.type(screen.getByRole('textbox'), 'https://example.com/stac');
  await user.click(screen.getByRole('button', { name: /connect/i }));
  await waitFor(() => screen.getByText('Test Collection'));
  await user.click(screen.getByText('Test Collection'));
  await waitFor(() => screen.getByTestId('stac-search-filters'));
  return user;
}


describe('StacImportForm result thumbnails', () => {
  test('a thumbnail is requested without a referrer', async () => {
    await driveToItemsStep({
      items: [makeItem('with-thumb', { thumbnail_href: 'https://tiles.example.org/t.png' })],
      matched: 1,
      returned: 1,
    });

    await waitFor(() =>
      expect(document.querySelector('img[src="https://tiles.example.org/t.png"]')).toHaveAttribute(
        'referrerpolicy',
        'no-referrer',
      ),
    );
  });
});
