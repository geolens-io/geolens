/**
 * The route id the builder's local state was loaded for, or null while it holds
 * another map or none. `routeMapId` is the id in the response fetched for
 * `routeId`; the route may spell it any way the API accepts.
 */
export function hydratedRouteId(
  routeId: string | undefined,
  routeMapId: string | undefined,
  layersMapId: string | null,
): string | null {
  return routeId && routeMapId && routeMapId === layersMapId ? routeId : null;
}
