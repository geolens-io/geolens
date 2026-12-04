import { describe, it, expect } from 'vitest';
import { hydratedRouteId } from '@/lib/builder/hydrated-route-id';

describe('hydratedRouteId', () => {
  const canonical = '0f8fad5b-d9cb-469f-a165-70867728950e';

  it.each([
    ['urn:uuid:0f8fad5b-d9cb-469f-a165-70867728950e'],
    ['{0F8FAD5B-D9CB-469F-A165-70867728950E}'],
    ['0F8FAD5BD9CB469FA16570867728950E'],
  ])('names the route %s once its map is the one hydrated', (routeId) => {
    expect(hydratedRouteId(routeId, canonical, canonical)).toBe(routeId);
  });

  it('is null while the builder still holds another map', () => {
    expect(hydratedRouteId('map-b', 'map-b', 'map-a')).toBeNull();
  });

  it('is null while the route\'s map is loading', () => {
    expect(hydratedRouteId('map-b', undefined, 'map-a')).toBeNull();
  });
});
