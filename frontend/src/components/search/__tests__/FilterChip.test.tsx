import { render, screen } from '@/test/test-utils';
import { FilterChip } from '@/components/search/FilterChip';

it('breaks a label without spaces, so that the remove button stays inside the chip', () => {
  render(<FilterChip label={'keyword'.repeat(16)} onRemove={vi.fn()} />);
  expect(screen.getByRole('button').parentElement).toHaveClass('max-w-full', '[overflow-wrap:anywhere]');
});
