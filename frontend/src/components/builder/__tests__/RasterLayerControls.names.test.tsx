import { render, screen } from '@/test/test-utils';
import { RasterLayerControls } from '../RasterLayerControls';

it('names the resampling list', () => {
  render(<RasterLayerControls paint={{}} opacity={1} onPaintChange={vi.fn()} />);
  expect(screen.getByRole('combobox', { name: 'Resampling' })).toBeInTheDocument();
});
