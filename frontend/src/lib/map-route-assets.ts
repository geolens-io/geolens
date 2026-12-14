// The gate and lazy components use the same imports so the browser shares
// each download between speculative loading, rendering and startup recovery.
export const loadMapVendor = () => import('maplibre-gl');
export const loadBuilderPage = () => import('@/pages/MapBuilderPage');
export const loadBuilderCanvas = () => import('@/components/builder/BuilderMap');
export const loadViewerPage = () => import('@/pages/PublicMapViewerPage');
export const loadViewerCanvas = () => import('@/components/viewer/ViewerMap');

export const preloadViewer = () => Promise.all([loadViewerPage(), loadViewerCanvas()]);
