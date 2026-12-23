import { describe, expect, it, vi } from 'vitest';
import { render, screen } from '@/test/test-utils';
import { RelatedDatasets } from '../RelatedDatasets';

const item = { name: 'n', similarity: 0.5, band_count: null };
vi.mock('@/components/dataset/hooks/use-records', () => ({
  useRelatedDatasets: () => ({
    isLoading: false,
    isError: false,
    data: {
      items: [
        { ...item, id: 'a', record_type: 'table', feature_count: 21124 },
        { ...item, id: 'b', record_type: 'vector_dataset', feature_count: 1 },
      ],
    },
  }),
}));

describe('RelatedDatasets counts', () => {
  it('counts a table in rows and groups thousands', () => {
    render(<RelatedDatasets datasetId="ds" />);

    expect(screen.getByText('21,124 rows')).toBeInTheDocument();
    expect(screen.getByText('1 feature')).toBeInTheDocument();
  });
});
