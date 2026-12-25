import { render, screen } from '@/test/test-utils';
import { BasemapNotice } from '../BasemapNotice';

afterEach(() => vi.unstubAllGlobals());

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
  vi.spyOn(notice, 'offsetHeight', 'get').mockReturnValue(66);
  resized();
  expect(frame.style.getPropertyValue('--basemap-notice-height')).toBe('72px');
  rerender(<div data-map-frame data-testid="frame" />);
  expect(frame.style.getPropertyValue('--basemap-notice-height')).toBe('');
});
