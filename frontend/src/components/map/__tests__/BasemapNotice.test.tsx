import { render, screen } from '@/test/test-utils';
import { BasemapNotice } from '../BasemapNotice';

it('lies above the legend and marks itself so the legend makes room', () => {
  render(<BasemapNotice onRetry={vi.fn()} />);
  const notice = screen.getByRole('status');
  expect(notice).toHaveClass('z-30');
  expect(notice).toHaveAttribute('data-basemap-notice');
});
