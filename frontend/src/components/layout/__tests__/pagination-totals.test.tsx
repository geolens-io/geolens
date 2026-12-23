import { describe, expect, it, vi } from 'vitest';
import { render, screen } from '@/test/test-utils';
import { DataTablePagination } from '@/components/admin/DataTablePagination';
import { Pagination } from '../Pagination';

describe('pagination totals', () => {
  it('groups thousands in both pagers', () => {
    render(
      <>
        <DataTablePagination page={0} totalPages={2} rangeStart={1} rangeEnd={25} total={36249} onPageChange={vi.fn()} />
        <Pagination offset={2000} limit={25} total={22314} onPageChange={vi.fn()} />
      </>,
    );

    expect(screen.getByText('Showing 1-25 of 36,249')).toBeInTheDocument();
    expect(screen.getByText('Showing 2,001-2,025 of 22,314')).toBeInTheDocument();
  });
});
