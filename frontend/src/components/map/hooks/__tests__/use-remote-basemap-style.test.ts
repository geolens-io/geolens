import { act, renderHook, waitFor } from '@testing-library/react';
import type { StyleSpecification } from 'maplibre-gl';
import { useRemoteBasemapStyle } from '../use-remote-basemap-style';

const preset = {
  id: 'preset',
  label: 'Preset',
  url: 'https://tiles.example.test/styles/positron',
  enabled: true,
  is_preset: true,
};

const style: StyleSpecification = {
  version: 8,
  sources: {},
  layers: [{ id: 'water', type: 'background' }],
};

describe('useRemoteBasemapStyle', () => {
  const fetchMock = vi.fn();

  beforeEach(() => {
    fetchMock.mockReset();
    vi.stubGlobal('fetch', fetchMock);
  });

  afterEach(() => vi.unstubAllGlobals());

  it('keeps inline raster attribution and bundled glyphs without fetching style JSON', () => {
    const entry = { ...preset, url: '/{z}/{x}/{y}.png', attribution: 'Local tiles' };
    const { result } = renderHook(() => useRemoteBasemapStyle({ entry }));
    expect(result.current.mapStyle.sources.basemap).toMatchObject({ attribution: 'Local tiles' });
    expect(result.current.mapStyle.glyphs).toContain(window.location.origin);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('shows bundled glyphs from the first render, then sanitizes the preset and fires callbacks', async () => {
    fetchMock.mockResolvedValueOnce({
      ok: true,
      json: async () => ({
        ...style,
        sources: { area: { type: 'geojson', data: { type: 'FeatureCollection', features: [] } } },
        layers: [{ id: 'fill', type: 'fill', source: 'area', paint: { 'fill-pattern': 'wood-pattern' } }],
      }),
    });
    const onFetchStart = vi.fn();
    const onFetchSuccess = vi.fn();
    const renders: StyleSpecification[] = [];
    const { result } = renderHook(() => {
      const state = useRemoteBasemapStyle({ entry: preset, onFetchStart, onFetchSuccess });
      renders.push(state.mapStyle);
      return state;
    });
    expect(renders[0].glyphs).toContain(window.location.origin);
    expect(onFetchStart).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(onFetchSuccess).toHaveBeenCalledTimes(1));
    expect(result.current.mapStyle.layers[0]).toMatchObject({ id: 'fill', paint: {} });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('preserves a custom style’s sprite-backed fill pattern under /styles/', async () => {
    const entry = { ...preset, url: '/styles/woods.json', is_preset: false };
    const woods = {
      ...style,
      sprite: '/sprites/woods',
      sources: { area: { type: 'geojson', data: { type: 'FeatureCollection', features: [] } } },
      layers: [{ id: 'fill', type: 'fill', source: 'area', paint: { 'fill-pattern': 'forest' } }],
    };
    fetchMock.mockResolvedValueOnce({ ok: true, json: async () => woods });
    const { result } = renderHook(() => useRemoteBasemapStyle({ entry }));
    await waitFor(() => expect(result.current.mapStyle.sprite).toBe(woods.sprite));
    expect(result.current.mapStyle.layers[0]).toMatchObject({ paint: { 'fill-pattern': 'forest' } });
  });

  it.each([
    { version: 8 },
    { ...style, layers: [{ id: 'bad', type: 'fill', source: 'missing' }] },
  ])('keeps the local style when MapLibre cannot load %j', async (invalid) => {
    fetchMock.mockResolvedValueOnce({ ok: true, json: async () => invalid });
    const { result } = renderHook(() => useRemoteBasemapStyle({ entry: preset }));
    const blank = result.current.mapStyle;
    await waitFor(() => expect(result.current.failed).toBe(true));
    expect(result.current.mapStyle).toBe(blank);
  });

  it('clears terrain before swapping in a style that arrives after the map loads', async () => {
    let resolveFetch: (value: unknown) => void = () => {};
    fetchMock.mockReturnValueOnce(new Promise((resolve) => { resolveFetch = resolve; }));
    const beforeSwap = vi.fn();
    const { result } = renderHook(() => useRemoteBasemapStyle({ entry: preset, beforeSwap }));
    expect(beforeSwap).not.toHaveBeenCalled();
    const blank = result.current.mapStyle;
    beforeSwap.mockImplementation(() => expect(result.current.mapStyle).toBe(blank));
    resolveFetch({ ok: true, json: async () => style });
    await waitFor(() => expect(result.current.mapStyle).toEqual(style));
    expect(beforeSwap).toHaveBeenCalledTimes(1);
  });

  it('aborts a removed provider and ignores its late response', async () => {
    let resolveFetch: (value: unknown) => void = () => {};
    fetchMock.mockReturnValueOnce(new Promise((resolve) => { resolveFetch = resolve; }));
    const { result, rerender } = renderHook(
      (enabled) => useRemoteBasemapStyle({ entry: { ...preset, enabled } }),
      { initialProps: true },
    );
    const blank = result.current.mapStyle;
    rerender(false);
    expect(fetchMock.mock.calls[0][1].signal.aborted).toBe(true);
    await act(async () => resolveFetch({ ok: true, json: async () => style }));
    expect(result.current.mapStyle).toBe(blank);
    expect(result.current.failed).toBe(false);
  });
});
