import { useState } from 'react';
import userEvent from '@testing-library/user-event';
import { render, screen } from '@/test/test-utils';
import { Pagination } from '../Pagination';

describe('Pagination', () => {
  it('is a named navigation landmark', () => {
    render(<Pagination total={120} offset={0} limit={20} onPageChange={vi.fn()} />);
    expect(screen.getByRole('navigation', { name: 'Pagination' })).toBeInTheDocument();
  });

  it.each([
    { direction: 'Previous', destination: '1 / 5', finalOffset: 0 },
    { direction: 'Next', destination: '5 / 5', finalOffset: 80 },
  ])('keeps focus in pagination when $direction reaches its boundary', async ({ direction, destination, finalOffset }) => {
    const user = userEvent.setup();
    const onPageChange = vi.fn();
    function TestPagination() {
      const [offset, setOffset] = useState(40);
      return (
        <Pagination total={81} offset={offset} limit={20} onPageChange={(nextOffset) => {
          onPageChange(nextOffset);
          setOffset(nextOffset);
        }} />
      );
    }
    render(<TestPagination />);

    await user.tab();
    if (direction === 'Next') await user.tab();
    const control = screen.getByRole('button', { name: direction });
    expect(control).toHaveFocus();

    await user.keyboard('{Enter}');
    expect(control).toHaveFocus();

    await user.keyboard('{Enter}');
    expect(control).toBeDisabled();
    expect(screen.getByText(destination)).toHaveFocus();
    expect(onPageChange).toHaveBeenLastCalledWith(finalOffset);

    await user.keyboard('{Enter}');
    expect(onPageChange).toHaveBeenCalledTimes(2);
  });
});
