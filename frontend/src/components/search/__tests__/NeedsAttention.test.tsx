import { render, screen, within } from '@/test/test-utils';
import userEvent from '@testing-library/user-event';
import { AttentionReasons, NeedsAttentionFilter } from '../NeedsAttention';
import { SearchResultList } from '../SearchResultList';
import { useSearchStore } from '@/stores/search-store';
import type { OGCRecordResponse } from '@/types/api';

function feature(attentionReasons: OGCRecordResponse['properties']['attention_reasons']): OGCRecordResponse {
  return {
    type: 'Feature',
    id: 'dataset-1',
    time: {},
    geometry: null,
    properties: {
      title: 'Roads',
      record_type: 'vector_dataset',
      geometry_type: 'Point',
      feature_count: 3,
      attention_reasons: attentionReasons,
    },
    links: [],
  } as unknown as OGCRecordResponse;
}

const permissions = vi.hoisted(() => ({ edit: true }));
vi.mock('@/hooks/use-permissions', () => ({
  usePermissions: () => ({
    can: (capability: string) => capability === 'edit_metadata' && permissions.edit,
  }),
}));

describe('NeedsAttentionFilter', () => {
  afterEach(() => {
    useSearchStore.getState().resetFilters();
    permissions.edit = true;
  });

  it('is not offered to someone who can edit no dataset', () => {
    permissions.edit = false;
    const { container } = render(<NeedsAttentionFilter />);
    expect(container).toBeEmptyDOMElement();
  });

  it('is a labelled checkbox that turns the filter on and off from the keyboard', async () => {
    const user = userEvent.setup();
    render(<NeedsAttentionFilter />);

    const checkbox = screen.getByRole('checkbox', { name: 'Needs attention' });
    expect(checkbox).toHaveAccessibleDescription(/whose latest refresh failed or was blocked/);
    checkbox.focus();
    await user.keyboard(' ');
    expect(useSearchStore.getState().needs_attention).toBe(true);
    expect(useSearchStore.getState().toParams().needs_attention).toBe('true');
    // The counts beside the filter describe the filtered list.
    expect(useSearchStore.getState().toParams('facets').needs_attention).toBe('true');

    await user.keyboard(' ');
    expect(useSearchStore.getState().needs_attention).toBe(false);
    expect(useSearchStore.getState().toParams().needs_attention).toBeUndefined();
  });

  it('round-trips through the address', () => {
    useSearchStore.getState().restoreParams({ needs_attention: 'true' });
    expect(useSearchStore.getState().needs_attention).toBe(true);
    useSearchStore.getState().restoreParams({});
    expect(useSearchStore.getState().needs_attention).toBe(false);
  });
});

describe('AttentionReasons', () => {
  it('names each reason in text and links to the dataset\'s Source panel', () => {
    render(<AttentionReasons feature={feature(['source_missing', 'refresh_failed'])} />);

    const block = screen.getByTestId('attention-reasons');
    expect(block).toHaveTextContent('Needs attention: Source missing · Latest refresh failed');
    const link = within(block).getByRole('link', { name: 'Review source of Roads' });
    expect(link).toHaveAttribute('href', '/datasets/dataset-1#sources');
  });

  it('renders nothing for a result listed without the filter', () => {
    const { container } = render(<AttentionReasons feature={feature(null)} />);
    expect(container).toBeEmptyDOMElement();
  });

  it('sits beside the result card, not inside its link, in both densities', () => {
    for (const density of ['comfortable', 'compact'] as const) {
      const { unmount } = render(
        <SearchResultList features={[feature(['source_overdue'])]} density={density} />,
      );
      const card = screen.getByTestId('search-result-card');
      const reasons = screen.getByTestId('attention-reasons');
      expect(card).not.toContainElement(reasons);
      expect(reasons).toHaveTextContent('Refresh overdue');
      unmount();
    }
  });
});
