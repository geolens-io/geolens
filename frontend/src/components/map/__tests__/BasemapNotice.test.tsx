import { act, render, screen } from '@/test/test-utils';
import { BasemapNotice } from '../BasemapNotice';

beforeEach(() => { vi.useFakeTimers(); });
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it('lies above the legend and tells the map how much room it takes, until it goes', () => {
  let resized = () => {};
  vi.stubGlobal('ResizeObserver', class {
    constructor(callback: () => void) { resized = callback; }
    observe() {}
    disconnect() {}
  });
  const { rerender } = render(<div data-map-frame data-testid="frame"><BasemapNotice onRetry={vi.fn()} /></div>);
  const frame = screen.getByTestId('frame');
  const notice = screen.getByRole('status');
  expect(notice).toHaveClass('z-30');
  expect(frame.style.getPropertyValue('--basemap-notice-height')).toBe('6px');
  vi.spyOn(notice, 'offsetHeight', 'get').mockReturnValue(66);
  resized();
  // Inside the observer's callback the change would count as a page error.
  expect(frame.style.getPropertyValue('--basemap-notice-height')).toBe('6px');
  act(() => { vi.runAllTimers(); });
  expect(frame.style.getPropertyValue('--basemap-notice-height')).toBe('72px');
  resized();
  rerender(<div data-map-frame data-testid="frame" />);
  act(() => { vi.runAllTimers(); });
  expect(frame.style.getPropertyValue('--basemap-notice-height')).toBe('');
});
