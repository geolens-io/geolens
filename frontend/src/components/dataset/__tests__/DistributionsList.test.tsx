import { fireEvent, render, screen, waitFor, within } from '@/test/test-utils';
import userEvent from '@testing-library/user-event';
import { toast } from 'sonner';
import { changeTestLanguage } from '@/test/i18n';
import {
  useDistributions,
  useSetPrimaryDistribution,
} from '@/components/dataset/hooks/use-records';
import { useTileConfig } from '@/hooks/use-settings';
import { resolveDistributionUrl } from '@/lib/dataset-access';
import { authenticatedDownload, downloadCog } from '@/api/datasets';
import {
  DistributionsList,
  distributionShortName,
  getDistributionGroup,
} from '@/components/dataset/DistributionsList';

vi.mock('@/components/dataset/hooks/use-records', () => ({
  useDistributions: vi.fn(),
  useSetPrimaryDistribution: vi.fn(),
}));

vi.mock('@/hooks/use-settings', () => ({
  useTileConfig: vi.fn(),
}));

vi.mock('sonner', () => ({
  toast: { error: vi.fn(), success: vi.fn(), warning: vi.fn() },
}));

// A plain <a href download> browser navigation carries no
// Authorization header, so a private/unpublished dataset's export endpoint
// would reject it as anonymous. Same-origin distributions route through
// this authenticated helper instead. Its fetch and token-refresh machinery
// is covered at the api/client.test.ts level already.
vi.mock('@/api/datasets', () => ({
  authenticatedDownload: vi.fn(),
  downloadCog: vi.fn(),
}));

const mockUseDistributions = vi.mocked(useDistributions);
const mockUseSetPrimaryDistribution = vi.mocked(useSetPrimaryDistribution);
const mockUseTileConfig = vi.mocked(useTileConfig);
const mockAuthenticatedDownload = vi.mocked(authenticatedDownload);
const mutate = vi.fn();

/** A manual, non-primary "Viewer App" row alongside the three generated ones
 * used throughout this file — the only shape #1395's control can act on. */
const DISTRIBUTIONS_WITH_MANUAL_ROW = [
  {
    id: 'download-1',
    record_id: 'record-1',
    distribution_type: 'download',
    format: 'gpkg',
    url: '/datasets/1/export?format=gpkg',
    title: 'GeoPackage Download',
    description: null,
    protocol: 'HTTP',
    media_type: 'application/geopackage+sqlite3',
    is_primary: true,
    auto_generated: true,
  },
  {
    id: 'ogc-1',
    record_id: 'record-1',
    distribution_type: 'ogc_features',
    format: 'geojson',
    url: '/collections/1/items',
    title: 'OGC API Features',
    description: null,
    protocol: 'OGC:OAFeat',
    media_type: 'application/geo+json',
    is_primary: false,
    auto_generated: true,
  },
  {
    id: 'app-1',
    record_id: 'record-1',
    distribution_type: 'webApp',
    format: 'html',
    url: 'https://example.com/app',
    title: 'Viewer App',
    description: null,
    protocol: 'HTTPS',
    media_type: 'text/html',
    is_primary: false,
    auto_generated: false,
  },
];

describe('DistributionsList', () => {
  beforeEach(() => {
    mockUseDistributions.mockReturnValue({
      data: {
        distributions: [],
        total: 0,
      },
      isLoading: false,
    } as unknown as ReturnType<typeof useDistributions>);
    mockUseTileConfig.mockReturnValue({
      data: {
        cdn_base_url: null,
        public_app_url: 'https://catalog.example.com',
        public_api_url: 'https://catalog.example.com/api',
        public_base_url: 'https://catalog.example.com',
      },
    } as ReturnType<typeof useTileConfig>);
    mutate.mockReset();
    mockUseSetPrimaryDistribution.mockReturnValue({
      mutate,
      isPending: false,
      variables: undefined,
    } as unknown as ReturnType<typeof useSetPrimaryDistribution>);
  });

  it('maps backend distribution types into stable UI groups', () => {
    expect(getDistributionGroup('download')).toBe('download');
    expect(getDistributionGroup('ogc_features')).toBe('api');
    expect(getDistributionGroup('ogcService')).toBe('api');
    expect(getDistributionGroup('vector_tiles')).toBe('tiles');
    expect(getDistributionGroup('webApp')).toBe('other');
    expect(getDistributionGroup('unexpected_type')).toBe('other');
  });

  it('prefixes relative distribution URLs with the configured public base URL', () => {
    expect(resolveDistributionUrl('/datasets/1/export?format=gpkg', 'https://catalog.example.com/api')).toBe(
      'https://catalog.example.com/api/datasets/1/export?format=gpkg',
    );
    expect(resolveDistributionUrl('collections/1/items', 'https://catalog.example.com/api/')).toBe(
      'https://catalog.example.com/api/collections/1/items',
    );
    expect(resolveDistributionUrl('/tiles/data.example/{z}/{x}/{y}.pbf', 'https://catalog.example.com/api')).toBe(
      'https://catalog.example.com/api/tiles/data.example/{z}/{x}/{y}.pbf',
    );
    expect(resolveDistributionUrl('https://example.com/app', 'https://catalog.example.com/api')).toBe(
      'https://example.com/app',
    );
  });

  it.each([
    ['absolute', 'https://h.example/it\u0085ems\n\x1b\x03\r', 'https://h.example/items'],
    ['absolute after a line break', '\nhttps://h.example/items', 'https://h.example/items'],
    ['relative', '/collections/1\n/items', 'https://catalog.example.com/api/collections/1/items'],
  ])('drops control characters from an address that is %s', (_label, url, expected) => {
    expect(resolveDistributionUrl(url, 'https://catalog.example.com/api')).toBe(expected);
  });

  it.each(['\n', '\x1b', '\x03'])('copies an address stored with %j as one line without it', async (control) => {
    const user = userEvent.setup();
    const writeText = vi.spyOn(navigator.clipboard, 'writeText').mockResolvedValue(undefined);
    mockUseDistributions.mockReturnValue({
      data: {
        distributions: [{
          ...DISTRIBUTIONS_WITH_MANUAL_ROW[0],
          id: 'ogc-1',
          auto_generated: false,
          distribution_type: 'ogc_features',
          format: 'GeoJSON',
          title: 'Parcels',
          url: `https://h.example/items${control}next${control}`,
        }],
        total: 1,
      },
      isLoading: false,
    } as unknown as ReturnType<typeof useDistributions>);
    render(<DistributionsList recordId="record-1" />);

    await user.click(screen.getByRole('button', { name: /copy/i }));

    expect(writeText).toHaveBeenCalledWith('https://h.example/itemsnext');
  });

  it('renders api, tile, and fallback sections from normalized backend types', () => {
    mockUseDistributions.mockReturnValue({
      data: {
        distributions: [
          {
            id: 'download-1',
            record_id: 'record-1',
            distribution_type: 'download',
            format: 'gpkg',
            url: '/datasets/1/export?format=gpkg',
            title: 'GeoPackage Download',
            description: null,
            protocol: 'HTTP',
            media_type: 'application/geopackage+sqlite3',
            is_primary: true,
            auto_generated: true,
          },
          {
            id: 'ogc-1',
            record_id: 'record-1',
            distribution_type: 'ogc_features',
            format: 'geojson',
            url: '/collections/1/items',
            title: 'OGC API Features',
            description: null,
            protocol: 'OGC:OAFeat',
            media_type: 'application/geo+json',
            is_primary: false,
            auto_generated: true,
          },
          {
            id: 'tiles-1',
            record_id: 'record-1',
            distribution_type: 'vector_tiles',
            format: 'pbf',
            url: '/tiles/data.example/{z}/{x}/{y}.pbf',
            title: 'Vector Tiles',
            description: null,
            protocol: 'XYZ',
            media_type: 'application/vnd.mapbox-vector-tile',
            is_primary: false,
            auto_generated: true,
          },
          {
            id: 'app-1',
            record_id: 'record-1',
            distribution_type: 'webApp',
            format: 'html',
            url: 'https://example.com/app',
            title: 'Viewer App',
            description: null,
            protocol: 'HTTPS',
            media_type: 'text/html',
            is_primary: false,
            auto_generated: false,
          },
        ],
        total: 4,
      },
      isLoading: false,
    } as unknown as ReturnType<typeof useDistributions>);

    render(<DistributionsList recordId="record-1" />);

    expect(screen.getByText('Downloads')).toBeInTheDocument();
    expect(screen.getByText('API Endpoints')).toBeInTheDocument();
    expect(screen.getByText('Tile Services')).toBeInTheDocument();
    expect(screen.getByText('Additional Access')).toBeInTheDocument();

    expect(screen.getByText('OGC API Features')).toBeInTheDocument();
    expect(screen.getByText('Vector Tiles')).toBeInTheDocument();
    expect(screen.getByText('Viewer App')).toBeInTheDocument();
    expect(screen.getByText('https://catalog.example.com/api/datasets/1/export?format=gpkg')).toBeInTheDocument();
    expect(screen.getByText('https://catalog.example.com/api/collections/1/items')).toBeInTheDocument();
    expect(screen.getByText('https://catalog.example.com/api/tiles/data.example/{z}/{x}/{y}.pbf')).toBeInTheDocument();
    expect(screen.getByText('https://example.com/app')).toBeInTheDocument();
  });

  describe('compact rows', () => {
    beforeEach(() => {
      mockUseDistributions.mockReturnValue({
        data: { distributions: DISTRIBUTIONS_WITH_MANUAL_ROW, total: 3 },
        isLoading: false,
      } as unknown as ReturnType<typeof useDistributions>);
    });

    it('puts format, title, URL and both actions on one row without an "(auto)" chip', () => {
      render(<DistributionsList recordId="record-1" />);

      const row = screen.getByText('GeoPackage Download').closest('li') as HTMLElement;
      expect(within(row).getByText('gpkg')).toBeInTheDocument();
      expect(within(row).getByText('https://catalog.example.com/api/datasets/1/export?format=gpkg')).toBeInTheDocument();
      expect(within(row).getByRole('button', { name: 'Download GeoPackage' })).toBeInTheDocument();
      expect(within(row).getByRole('button', { name: 'Copy GeoPackage URL' })).toBeInTheDocument();
      expect(screen.queryByText(/\(auto\)/)).not.toBeInTheDocument();
    });

    it('keeps the open link on an external api row such as an ArcGIS REST service', () => {
      mockUseDistributions.mockReturnValue({
        data: {
          distributions: [{
            id: 'ext-api-1', record_id: 'record-1', distribution_type: 'ogcService', format: 'json',
            url: 'https://services.example.com/arcgis/rest/services/x/FeatureServer', title: 'ArcGIS Service',
            description: null, protocol: 'HTTPS', media_type: 'application/json', is_primary: false, auto_generated: false,
          }],
          total: 1,
        },
        isLoading: false,
      } as unknown as ReturnType<typeof useDistributions>);
      render(<DistributionsList recordId="record-1" />);

      expect(screen.getByRole('link', { name: 'Download ArcGIS Service' })).toHaveAttribute(
        'href',
        'https://services.example.com/arcgis/rest/services/x/FeatureServer',
      );
    });

    it('gives an OGC API endpoint row a copy button but no download button', () => {
      render(<DistributionsList recordId="record-1" />);

      const row = screen.getByText('OGC API Features').closest('li') as HTMLElement;
      expect(within(row).getByRole('button', { name: 'Copy OGC API Features URL' })).toBeInTheDocument();
      expect(within(row).queryByRole('button', { name: /^Download/ })).not.toBeInTheDocument();
    });

    it('saves an export row as <dataset title>.<ext>, a shapefile as a zip', async () => {
      const user = userEvent.setup();
      mockAuthenticatedDownload.mockResolvedValue(undefined);
      mockUseDistributions.mockReturnValue({
        data: {
          distributions: [{
            ...DISTRIBUTIONS_WITH_MANUAL_ROW[0],
            id: 'shp-1',
            format: 'shp',
            title: 'Shapefile Download',
            url: '/datasets/1/export?format=shp',
          }],
          total: 1,
        },
        isLoading: false,
      } as unknown as ReturnType<typeof useDistributions>);
      render(<DistributionsList recordId="record-1" datasetTitle="Manhattan Building Heights" />);

      const download = screen.getByRole('button', { name: 'Download Shapefile' });
      expect(download).toHaveAccessibleDescription(/field names and text/i);
      expect(screen.getByText(/field names and text/i)).toBeVisible();
      await user.click(download);

      expect(mockAuthenticatedDownload).toHaveBeenCalledWith(
        '/api/datasets/1/export?format=shp',
        'Manhattan Building Heights.zip',
      );
    });

    it('keeps a manual row named after itself even when its format matches an export', async () => {
      const user = userEvent.setup();
      mockAuthenticatedDownload.mockResolvedValue(undefined);
      mockUseDistributions.mockReturnValue({
        data: {
          distributions: [{
            ...DISTRIBUTIONS_WITH_MANUAL_ROW[0],
            id: 'manual-shp',
            auto_generated: false,
            format: 'shp',
            title: 'Raw roads',
            url: '/datasets/1/files/roads.shp',
          }],
          total: 1,
        },
        isLoading: false,
      } as unknown as ReturnType<typeof useDistributions>);
      render(<DistributionsList recordId="record-1" datasetTitle="Manhattan Building Heights" />);

      expect(screen.queryByText(/field names and text/i)).not.toBeInTheDocument();
      await user.click(screen.getByRole('button', { name: /^Download\b/ }));

      expect(mockAuthenticatedDownload).toHaveBeenCalledWith(expect.any(String), 'Raw roads.shp');
    });

    it.each([
      ['with the dataset title', 'Manhattan Building Heights', /FROM 'Manhattan Building Heights\.parquet'/],
      ['with the row title when no dataset title is given', undefined, /FROM 'GeoParquet Download\.parquet'/],
      ['without the control characters of a title', "a\x03\n.shell 'id'\n", /FROM 'a\.shell ''id''\.parquet'/],
    ])('offers a DuckDB snippet for the GeoParquet download %s', (_name, datasetTitle, expected) => {
      mockUseDistributions.mockReturnValue({
        data: {
          distributions: [{
            ...DISTRIBUTIONS_WITH_MANUAL_ROW[0],
            id: 'parquet-1',
            format: 'parquet',
            title: 'GeoParquet Download',
            url: '/datasets/1/export?format=parquet',
          }],
          total: 1,
        },
        isLoading: false,
      } as unknown as ReturnType<typeof useDistributions>);
      render(<DistributionsList recordId="record-1" datasetTitle={datasetTitle} />);

      expect(screen.getByText(expected)).toBeInTheDocument();
      expect(screen.getByRole('region', { name: 'Query with DuckDB' })).toHaveAttribute('tabindex', '0');
    });
  });

  // Each distribution row offers a way to fetch the resource, not just copy
  // its URL.
  //
  // A plain <a href download> is a bare browser navigation with no
  // Authorization header — a private/unpublished dataset's export endpoint
  // would reject it as anonymous. Same-origin (relative-url) distributions
  // download through authenticatedDownload; an already-absolute url (a manual distribution
  // pointing off-site, e.g. the "Viewer App" row) stays a plain link, since
  // it is not a GeoLens API resource and must never receive the session's
  // bearer token.
  describe('download control (#1856 / #1863)', () => {
    beforeEach(() => {
      mockUseDistributions.mockReturnValue({
        data: { distributions: DISTRIBUTIONS_WITH_MANUAL_ROW, total: 3 },
        isLoading: false,
      } as unknown as ReturnType<typeof useDistributions>);
      mockAuthenticatedDownload.mockReset();
      mockAuthenticatedDownload.mockResolvedValue(undefined);
    });

    it('downloads a same-origin distribution through the authenticated fetch, not a bare link', async () => {
      const user = userEvent.setup();
      render(<DistributionsList recordId="record-1" />);

      // A relative-url download row is a button, not a link — a bare
      // <a href> would carry no auth token. The OGC endpoint row has none.
      const buttons = screen.getAllByRole('button', { name: /^Download\b/ });
      expect(buttons).toHaveLength(1);

      await user.click(buttons[0]);

      expect(mockAuthenticatedDownload).toHaveBeenCalledTimes(1);
      expect(mockAuthenticatedDownload).toHaveBeenCalledWith(
        '/api/datasets/1/export?format=gpkg',
        'GeoPackage Download.gpkg',
      );
    });

    it('keeps a plain external link for an absolute-url manual distribution, never routing it through the authenticated fetch', () => {
      render(<DistributionsList recordId="record-1" />);

      const links = screen.getAllByRole('link', { name: 'Download Viewer App' });
      expect(links).toHaveLength(1);
      expect(links[0]).toHaveAttribute('href', 'https://example.com/app');
      expect(links[0]).toHaveAttribute('target', '_blank');
      expect(links[0].getAttribute('rel')).toContain('noopener');
      // No download attribute here on purpose — download is meaningless
      // cross-origin, and this is not a resource authenticatedDownload
      // should ever be asked to fetch with our token.
      expect(mockAuthenticatedDownload).not.toHaveBeenCalled();
    });

    // Treating EVERY absolute url as external would mean a manual
    // distribution typed out in full against this instance's own API (rather
    // than relative) never got the bearer token either.
    it('downloads an absolute same-origin distribution through the authenticated fetch, not a plain link', async () => {
      const sameOriginUrl = `${window.location.origin}/api/datasets/1/export?format=gpkg`;
      mockUseDistributions.mockReturnValue({
        data: {
          distributions: [
            {
              id: 'same-origin-1',
              record_id: 'record-1',
              distribution_type: 'download',
              format: 'gpkg',
              url: sameOriginUrl,
              title: 'GeoPackage Download',
              description: null,
              protocol: 'HTTP',
              media_type: 'application/geopackage+sqlite3',
              is_primary: false,
              auto_generated: false,
            },
          ],
          total: 1,
        },
        isLoading: false,
      } as unknown as ReturnType<typeof useDistributions>);

      const user = userEvent.setup();
      render(<DistributionsList recordId="record-1" />);

      const button = screen.getByRole('button', { name: /^Download\b/ });
      await user.click(button);

      expect(mockAuthenticatedDownload).toHaveBeenCalledTimes(1);
      expect(mockAuthenticatedDownload).toHaveBeenCalledWith(
        sameOriginUrl,
        'GeoPackage Download.gpkg',
      );
    });

    it('shows an error toast and re-enables the button when the authenticated download fails', async () => {
      mockAuthenticatedDownload.mockRejectedValueOnce(new Error('Access denied'));
      const user = userEvent.setup();
      render(<DistributionsList recordId="record-1" />);

      const [firstButton] = screen.getAllByRole('button', { name: /^Download\b/ });
      await user.click(firstButton);

      await waitFor(() => expect(toast.error).toHaveBeenCalledWith('Access denied'));
      expect(firstButton).not.toBeDisabled();
    });

    // The copy button's behavior must be unchanged by the P1 fix — same
    // resolved-URL clipboard write as before, on every row regardless of
    // same-origin vs. external.
    it('leaves the copy button unchanged', async () => {
      const user = userEvent.setup();
      const writeText = vi.fn().mockResolvedValue(undefined);
      Object.defineProperty(navigator, 'clipboard', {
        value: { writeText },
        configurable: true,
      });
      render(<DistributionsList recordId="record-1" />);

      const copyButtons = screen.getAllByRole('button', { name: /^Copy .* URL$/ });
      expect(copyButtons).toHaveLength(3);

      await user.click(copyButtons[0]);
      expect(writeText).toHaveBeenCalledWith(
        'https://catalog.example.com/api/datasets/1/export?format=gpkg',
      );
      expect(mockAuthenticatedDownload).not.toHaveBeenCalled();
    });

    // A tile template names no literal resource, so copy is the only action.
    it('shows no download action for a vector-tile template row (copy only)', () => {
      mockUseDistributions.mockReturnValue({
        data: {
          distributions: [
            {
              id: 'tiles-1',
              record_id: 'record-1',
              distribution_type: 'vector_tiles',
              format: 'pbf',
              url: '/tiles/data.test_table/{z}/{x}/{y}.pbf',
              title: 'Vector Tiles',
              description: null,
              protocol: 'XYZ',
              media_type: 'application/vnd.mapbox-vector-tile',
              is_primary: false,
              auto_generated: true,
            },
          ],
          total: 1,
        },
        isLoading: false,
      } as unknown as ReturnType<typeof useDistributions>);

      render(<DistributionsList recordId="record-1" />);

      expect(screen.queryByRole('button', { name: /^Download\b/ })).not.toBeInTheDocument();
      expect(screen.queryByRole('link', { name: /^Download\b/ })).not.toBeInTheDocument();
      // The value is still reachable — just not fetchable as one file.
      expect(screen.getByRole('button', { name: /^Copy .* URL$/ })).toBeInTheDocument();
      expect(mockAuthenticatedDownload).not.toHaveBeenCalled();
    });

    describe('a row that stores a bare storage key', () => {
      const mockStoredFile = (format: string, url: string) =>
        mockUseDistributions.mockReturnValue({
          data: {
            distributions: [
              {
                id: 'raster-1',
                record_id: 'record-1',
                distribution_type: 'download',
                format,
                url,
                title: null,
                description: null,
                protocol: null,
                media_type: null,
                is_primary: false,
                auto_generated: false,
              },
            ],
            total: 1,
          },
          isLoading: false,
        } as unknown as ReturnType<typeof useDistributions>);

      it("shows, copies and downloads the raster's COG route", async () => {
        const user = userEvent.setup();
        const writeText = vi.fn().mockResolvedValue(undefined);
        Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true });
        mockStoredFile('geotiff', 'rasters/dataset-1/abc123sha256/source.cog.tif');

        render(<DistributionsList recordId="record-1" cogDatasetId="dataset-1" />);

        const route = 'https://catalog.example.com/api/datasets/dataset-1/download/cog';
        expect(screen.getByText(route)).toBeInTheDocument();
        expect(screen.getByText('COG Download')).toBeInTheDocument();
        await user.click(screen.getByRole('button', { name: /^Copy .* URL$/ }));
        expect(writeText).toHaveBeenCalledWith(route);

        await user.click(screen.getByRole('button', { name: /^Download\b/ }));
        expect(downloadCog).toHaveBeenCalledWith('dataset-1');
        expect(mockAuthenticatedDownload).not.toHaveBeenCalled();
      });

      it.each([
        ['private', 'published'],
        ['public', 'draft'],
      ] as const)('copies the COG route of a %s %s raster with a key, and shows it without', async (visibility, recordStatus) => {
        const user = userEvent.setup();
        const writeText = vi.fn().mockResolvedValue(undefined);
        Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true });
        mockStoredFile('geotiff', 'rasters/dataset-1/abc123sha256/source.cog.tif');

        render(<DistributionsList recordId="record-1" cogDatasetId="dataset-1" visibility={visibility} recordStatus={recordStatus} />);

        const route = 'https://catalog.example.com/api/datasets/dataset-1/download/cog';
        expect(screen.getByText(route)).toBeInTheDocument();
        await user.click(screen.getByRole('button', { name: /^Copy .* URL$/ }));
        expect(writeText).toHaveBeenCalledWith(`${route}?api_key={your_key}`);
      });

      it('shows and copies a public draft vector tile address with a key', async () => {
        const user = userEvent.setup();
        const writeText = vi.fn().mockResolvedValue(undefined);
        Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true });
        mockStoredFile('pbf', '/tiles/data.parks/{z}/{x}/{y}.pbf');
        const { data } = vi.mocked(useDistributions)('record-1');
        data!.distributions[0].distribution_type = 'vector_tiles';

        render(<DistributionsList recordId="record-1" visibility="public" recordStatus="draft" />);

        await user.click(screen.getByRole('button', { name: /^Copy .* URL$/ }));
        expect(writeText).toHaveBeenCalledWith(expect.stringMatching(/\.pbf\?api_key=\{your_key\}$/));
      });

      it('is left out when no route serves the file', () => {
        mockStoredFile('vrt', 'rasters/dataset-1/abc123sha256/source.vrt');

        render(<DistributionsList recordId="record-1" />);

        expect(screen.queryByText(/source\.vrt/)).not.toBeInTheDocument();
        expect(screen.queryByRole('button')).not.toBeInTheDocument();
      });
    });
  });

  describe('set-primary control', () => {
    beforeEach(() => {
      mockUseDistributions.mockReturnValue({
        data: { distributions: DISTRIBUTIONS_WITH_MANUAL_ROW, total: 3 },
        isLoading: false,
      } as unknown as ReturnType<typeof useDistributions>);
    });

    it('is not rendered for a reader (canEdit unset)', () => {
      render(<DistributionsList recordId="record-1" />);

      expect(screen.queryByRole('button', { name: /as primary/i })).not.toBeInTheDocument();
      expect(screen.queryByRole('button', { name: /primary distribution/i })).not.toBeInTheDocument();
    });

    it('is not rendered for a reader (canEdit explicitly false)', () => {
      render(<DistributionsList recordId="record-1" canEdit={false} />);

      expect(screen.queryByRole('button', { name: /as primary/i })).not.toBeInTheDocument();
    });

    it('renders for an owner, only on the manual non-primary row', () => {
      render(<DistributionsList recordId="record-1" canEdit />);

      // The two auto-generated rows (the primary GeoPackage and the
      // non-primary OGC Features row) never get the control — the backend
      // rejects any PATCH against an auto_generated distribution.
      expect(screen.getAllByRole('button', { name: /as primary/i })).toHaveLength(1);
      expect(
        screen.getByRole('button', { name: 'Set Viewer App (app-1) as primary' }),
      ).toBeInTheDocument();
    });

    // The accessible name names the row, so two
    // "Set as primary" buttons on the same page are distinguishable.
    // The discriminator is the row's own id, not a
    // (possibly-colliding, possibly-truncated) URL fragment.
    it('has an accessible name that names the distribution, not a label-for that could steal it', () => {
      render(<DistributionsList recordId="record-1" canEdit />);

      // getByRole computes the accessible name; a <label for> stealing a
      // button's name (as opposed to a plain aria-label) would make this
      // query fail even though the button is visible.
      const button = screen.getByRole('button', { name: /^Set Viewer App/ });
      expect(button).toBeInTheDocument();
      expect(button).toHaveAccessibleName('Set Viewer App (app-1) as primary');
    });

    it('PATCHes the clicked row when an owner sets it primary', () => {
      render(<DistributionsList recordId="record-1" canEdit />);

      fireEvent.click(screen.getByRole('button', { name: /^Set Viewer App/ }));

      expect(mutate).toHaveBeenCalledTimes(1);
      expect(mutate).toHaveBeenCalledWith('app-1');
    });

    it('disables the control and shows a spinner while its own PATCH is pending', () => {
      mockUseSetPrimaryDistribution.mockReturnValue({
        mutate,
        isPending: true,
        variables: 'app-1',
      } as unknown as ReturnType<typeof useSetPrimaryDistribution>);

      render(<DistributionsList recordId="record-1" canEdit />);

      expect(screen.getByRole('button', { name: /^Set Viewer App/ })).toBeDisabled();
    });

    // A second manual, non-primary row must go
    // disabled too while ANY promotion is in flight — not just the row that
    // was clicked — so a second click can't fire a concurrent PATCH that
    // races the first against uq_record_distribution_primary.
    it('disables every sibling set-primary control while one promotion is in flight', () => {
      mockUseDistributions.mockReturnValue({
        data: {
          distributions: [
            ...DISTRIBUTIONS_WITH_MANUAL_ROW,
            {
              id: 'app-2',
              record_id: 'record-1',
              distribution_type: 'offlineAccess',
              format: 'zip',
              url: 'https://example.com/offline.zip',
              title: 'Offline Bundle',
              description: null,
              protocol: 'HTTPS',
              media_type: 'application/zip',
              is_primary: false,
              auto_generated: false,
            },
          ],
          total: 4,
        },
        isLoading: false,
      } as unknown as ReturnType<typeof useDistributions>);
      // "Viewer App" is the one being promoted; "Offline Bundle" is idle but
      // must still go disabled.
      mockUseSetPrimaryDistribution.mockReturnValue({
        mutate,
        isPending: true,
        variables: 'app-1',
      } as unknown as ReturnType<typeof useSetPrimaryDistribution>);

      render(<DistributionsList recordId="record-1" canEdit />);

      expect(screen.getByRole('button', { name: /^Set Viewer App/ })).toBeDisabled();
      expect(screen.getByRole('button', { name: /^Set Offline Bundle/ })).toBeDisabled();
    });

    // uq_record_distribution covers
    // (record_id, distribution_type, format, url), not title — two manual
    // rows are free to share a title, and the accessible name must still
    // tell them apart.
    it('gives two manual rows with the same title distinct accessible names', () => {
      mockUseDistributions.mockReturnValue({
        data: {
          distributions: [
            {
              id: 'mirror-1',
              record_id: 'record-1',
              distribution_type: 'download',
              format: 'zip',
              url: 'https://mirror-a.example.com/archive.zip',
              title: 'Mirror',
              description: null,
              protocol: 'HTTPS',
              media_type: 'application/zip',
              is_primary: false,
              auto_generated: false,
            },
            {
              id: 'mirror-2',
              record_id: 'record-1',
              distribution_type: 'download',
              format: 'zip',
              url: 'https://mirror-b.example.com/archive.zip',
              title: 'Mirror',
              description: null,
              protocol: 'HTTPS',
              media_type: 'application/zip',
              is_primary: false,
              auto_generated: false,
            },
          ],
          total: 2,
        },
        isLoading: false,
      } as unknown as ReturnType<typeof useDistributions>);

      render(<DistributionsList recordId="record-1" canEdit />);

      const buttons = screen.getAllByRole('button', { name: /^Set Mirror/ });
      expect(buttons).toHaveLength(2);
      const names = buttons.map((b) => b.getAttribute('aria-label'));
      expect(new Set(names).size).toBe(2);

      fireEvent.click(buttons[1]);
      expect(mutate).toHaveBeenCalledWith('mirror-2');
    });
  });
});

describe('distribution button names', () => {
  const manual = (id: string, title: string, format = 'html') => ({
    ...DISTRIBUTIONS_WITH_MANUAL_ROW[2],
    id,
    title,
    format,
    url: `/datasets/1/${id}`,
    auto_generated: false,
  });

  it('tells rows apart when their shortened names collide, and keeps the short name otherwise', () => {
    mockUseDistributions.mockReturnValue({
      data: { distributions: [manual('r1', 'Roads', 'html'), manual('r2', 'Roads Download', 'csv'), manual('r3', 'Roads', 'html'), manual('s1', 'Rivers')], total: 4 },
      isLoading: false,
    } as unknown as ReturnType<typeof useDistributions>);
    render(<DistributionsList recordId="record-1" />);

    const labels = screen.getAllByRole('button', { name: /^Copy .* URL$/ }).map((b) => b.getAttribute('aria-label'));
    expect(labels).toEqual([
      'Copy Roads (html) #1 URL',
      'Copy Roads (csv) URL',
      'Copy Roads (html) #2 URL',
      'Copy Rivers URL',
    ]);
  });
});

describe('distribution button names in render order', () => {
  it('numbers colliding rows by their position on screen, not in the API list', () => {
    const base = DISTRIBUTIONS_WITH_MANUAL_ROW[0];
    mockUseDistributions.mockReturnValue({
      data: {
        distributions: [
          { ...DISTRIBUTIONS_WITH_MANUAL_ROW[2], id: 'w1', title: 'Roads', format: 'html', url: '/d/w1', auto_generated: false },
          { ...base, id: 'd1', title: 'Roads', format: 'html', url: '/d/d1', auto_generated: false, is_primary: false },
        ],
        total: 2,
      },
      isLoading: false,
    } as unknown as ReturnType<typeof useDistributions>);
    render(<DistributionsList recordId="record-1" />);

    const labels = screen.getAllByRole('button', { name: /^Copy .* URL$/ }).map((b) => b.getAttribute('aria-label'));
    expect(labels).toEqual(['Copy Roads (html) #1 URL', 'Copy Roads (html) #2 URL']);
  });
});

describe('distributionShortName', () => {
  const row = (title: string | null) =>
    ({ title, format: 'parquet' }) as Parameters<typeof distributionShortName>[0];

  it('drops a leading or trailing Download word from the title', () => {
    expect(distributionShortName(row('GeoParquet Download'))).toBe('GeoParquet');
    expect(distributionShortName(row('download: CSV'))).toBe('CSV');
  });

  it('falls back to the format when nothing is left', () => {
    expect(distributionShortName(row('Download'))).toBe('parquet');
    expect(distributionShortName(row(null))).toBe('parquet');
  });
});

describe('generated download titles', () => {
  afterEach(async () => {
    await changeTestLanguage('en');
  });

  function listWith(title: string, autoGenerated: boolean) {
    mockUseSetPrimaryDistribution.mockReturnValue({ mutate, isPending: false } as unknown as ReturnType<typeof useSetPrimaryDistribution>);
    mockUseTileConfig.mockReturnValue({ data: undefined } as unknown as ReturnType<typeof useTileConfig>);
    mockUseDistributions.mockReturnValue({
      data: {
        distributions: [
          {
            id: 'd-kml',
            record_id: 'record-1',
            distribution_type: 'download',
            format: 'kml',
            url: '/datasets/1/export?format=kml',
            title,
            description: null,
            protocol: 'HTTP',
            media_type: 'application/vnd.google-earth.kml+xml',
            is_primary: false,
            auto_generated: autoGenerated,
          },
        ],
        total: 1,
      },
      isLoading: false,
    } as unknown as ReturnType<typeof useDistributions>);
    render(<DistributionsList recordId="record-1" />);
  }

  it('shows a generated download in the UI language but keeps the button name', async () => {
    await changeTestLanguage('es');
    listWith('KML Download', true);

    expect(screen.getByText('Descarga de KML')).toBeInTheDocument();
    expect(screen.queryByText('KML Download')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Descargar KML' })).toBeInTheDocument();
  });

  it('leaves a title someone wrote alone', async () => {
    await changeTestLanguage('es');
    listWith('KML Download', false);

    expect(screen.getByText('KML Download')).toBeInTheDocument();
  });
});
