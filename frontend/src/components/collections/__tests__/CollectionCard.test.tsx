import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen } from '@/test/test-utils';
import { useAuthStore } from '@/stores/auth-store';
import type { CollectionResponse } from '@/types/api';
import { CollectionCard } from '../CollectionCard';

const capabilities = vi.hoisted(() => ({ held: ['manage_collections'] }));
vi.mock('@/hooks/use-permissions', () => ({
  usePermissions: () => ({ can: (capability: string) => capabilities.held.includes(capability) }),
}));

const collection = {
  id: 'c-1',
  name: 'Parks',
  description: 'Green space',
  dataset_count: 0,
  created_by: 'owner-1',
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-03-15T12:00:00Z',
  extent_bbox: null,
  temporal_start: null,
  temporal_end: null,
} as CollectionResponse;

describe('CollectionCard date', () => {
  it('shows when the collection was last updated, which is the default sort order', () => {
    render(<CollectionCard collection={collection} />);

    expect(screen.getByText(/^Updated .*2026$/)).toHaveTextContent('Mar 15');
  });
});

describe('CollectionCard with no countable datasets', () => {
  beforeEach(() => {
    capabilities.held = ['manage_collections'];
    useAuthStore.setState({ token: null, user: null });
  });

  it('tells a visitor only that there is nothing they can open', () => {
    render(<CollectionCard collection={collection} />);

    expect(screen.getByText('No datasets you can open')).toBeInTheDocument();
    expect(screen.queryByText('Empty')).not.toBeInTheDocument();
  });

  it('tells an editor who does not own the collection only that there is nothing they can open', () => {
    useAuthStore.setState({
      token: 'token',
      user: { id: 'editor-2', username: 'other', roles: ['editor'] } as never,
    });
    render(<CollectionCard collection={collection} />);

    expect(screen.getByText('No datasets you can open')).toBeInTheDocument();
    expect(screen.queryByText('Empty')).not.toBeInTheDocument();
  });

  it('tells a manager the collection is empty', () => {
    useAuthStore.setState({
      token: 'token',
      user: { id: 'owner-1', username: 'owner', roles: ['editor'] } as never,
    });
    render(<CollectionCard collection={collection} />);

    expect(screen.getByText('Empty')).toBeInTheDocument();
    expect(screen.queryByText('No datasets you can open')).not.toBeInTheDocument();
  });

  it('tells an owner whose role lost Manage Collections only that there is nothing they can open', () => {
    capabilities.held = [];
    useAuthStore.setState({
      token: 'token',
      user: { id: 'owner-1', username: 'owner', roles: ['editor'] } as never,
    });
    render(<CollectionCard collection={collection} />);

    expect(screen.queryByText('Empty')).not.toBeInTheDocument();
  });
});
