/** The first camera of a builder map: the saved view, or the administrator's default. */
import { render, screen } from '@/test/test-utils';
import { BuilderMap } from '../BuilderMap';

const settings = vi.hoisted(() => ({
  mapDefaults: { data: undefined as unknown, isLoading: true },
}));
vi.mock('@/hooks/use-settings', () => ({
  useBasemaps: () => ({ data: [] }),
  useMapDefaults: () => settings.mapDefaults,
  useTileConfig: () => ({ data: null }),
  useEnabledPlugins: () => ({ data: [], isLoading: false }),
}));
vi.mock('@/hooks/use-tile-token', () => ({
  useInvalidateTileTokens: () => vi.fn(),
  useTileTokens: () => [],
}));
vi.mock('@/hooks/use-webgl-recovery', () => ({
  useWebGLRecovery: () => ({ contextLost: false, reload: vi.fn() }),
}));
// Like MapLibre, reads the camera once, when the map mounts.
vi.mock('@vis.gl/react-maplibre', async () => {
  const { useState } = await import('react');
  return {
    Map: ({ initialViewState }: { initialViewState: unknown }) => {
      const [first] = useState(initialViewState);
      return <div data-testid="mapgl">{JSON.stringify(first)}</div>;
    },
    NavigationControl: () => null,
    ScaleControl: () => null,
  };
});

const camera = () => JSON.parse(screen.getByTestId('mapgl').textContent!);

beforeEach(() => {
  settings.mapDefaults = { data: undefined, isLoading: true };
});

it('opens a new map at a default view that loads after the page', () => {
  const { rerender } = render(<BuilderMap layers={[]} basemapStyle="blank" />);
  settings.mapDefaults = { data: { center_lng: 8.2, center_lat: 46.8, zoom: 6 }, isLoading: false };
  rerender(<BuilderMap layers={[]} basemapStyle="blank" showBasemapLabels />);

  expect(camera()).toMatchObject({ longitude: 8.2, latitude: 46.8, zoom: 6 });
});

it('opens a map with a saved view at once', () => {
  render(
    <BuilderMap layers={[]} basemapStyle="blank" initialViewState={{ center_lng: 1, center_lat: 2, zoom: 9 }} />,
  );

  expect(camera()).toMatchObject({ longitude: 1, latitude: 2, zoom: 9 });
});

it('falls back to the world view when the default cannot be read', () => {
  settings.mapDefaults = { data: undefined, isLoading: false };
  render(<BuilderMap layers={[]} basemapStyle="blank" />);

  expect(camera()).toMatchObject({ longitude: 0, latitude: 20, zoom: 2 });
});
