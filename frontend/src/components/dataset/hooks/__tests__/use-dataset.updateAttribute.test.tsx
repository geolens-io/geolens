import { createElement, type ReactNode } from 'react';
import { act, renderHook } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { describe, expect, it, vi } from 'vitest';

vi.mock('@/api/datasets', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/datasets')>()),
  updateAttribute: vi.fn(),
}));

import { updateAttribute } from '@/api/datasets';
import { useUpdateAttribute } from '@/components/dataset/hooks/use-dataset';

describe('useUpdateAttribute', () => {
  it('saves one after another so the last choice reaches the server last', async () => {
    const events: string[] = [];
    let releaseFirst: () => void = () => {};
    vi.mocked(updateAttribute).mockImplementation(async (_ds, _id, data) => {
      const tag = String(data.units);
      events.push(`start ${tag}`);
      if (tag === 'epoch_seconds') await new Promise<void>((r) => (releaseFirst = r));
      events.push(`end ${tag}`);
      return {} as never;
    });
    const client = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client }, children);
    const { result } = renderHook(() => useUpdateAttribute('ds-1'), { wrapper });

    let first!: Promise<unknown>;
    let second!: Promise<unknown>;
    act(() => {
      first = result.current.mutateAsync({ attributeId: 'a', data: { units: 'epoch_seconds' } });
      second = result.current.mutateAsync({ attributeId: 'a', data: { units: 'epoch_milliseconds' } });
    });
    await act(async () => {
      await Promise.resolve();
    });
    expect(events).toEqual(['start epoch_seconds']);

    await act(async () => {
      releaseFirst();
      await Promise.all([first, second]);
    });
    expect(events).toEqual([
      'start epoch_seconds',
      'end epoch_seconds',
      'start epoch_milliseconds',
      'end epoch_milliseconds',
    ]);
  });
});
