/**
 * The Data tab's height cap leaves the bottom space a floating launcher
 * (Ask AI) publishes as --floating-dock-inset, so the launcher doesn't cover
 * the pagination row.
 */
import { describe, it, expect, onTestFinished, vi } from 'vitest';
import { act, render, screen } from '@/test/test-utils';
import { DataTab } from '@/components/dataset/tabs/DataTab';
import type { AttributeTableProps } from '@/components/dataset/AttributeTable';

const table = vi.hoisted(() => ({ props: null as unknown }));
vi.mock('@/components/dataset/AttributeTable', () => ({
  AttributeTable: (props: unknown) => {
    table.props = props;
    return <input aria-label="open cell" />;
  },
}));

function reportNotice(height: number) {
  act(() => (table.props as AttributeTableProps).onNoticeHeightChange?.(height));
}
vi.mock('@/components/dataset/hooks/use-dataset', () => ({
  useAttributes: () => ({ data: undefined }),
}));

function root(container: HTMLElement): HTMLElement {
  return container.firstElementChild as HTMLElement;
}

describe('DataTab viewport cap', () => {
  it('reserves the floating dock inset under the table', () => {
    const { container } = render(<DataTab datasetId="ds" canEdit={false} />);
    expect(root(container).style.maxHeight).toContain('var(--floating-dock-inset, 1rem)');
  });

  it('reserves it in the expanded view too', () => {
    const { container } = render(<DataTab datasetId="ds" canEdit={false} expanded />);
    expect(root(container).style.height).toContain('var(--floating-dock-inset, 1rem)');
  });

  // jsdom has no layout: these pin the limits, not the rendered sizes.
  it.each([
    ['maxHeight', false],
    ['height', true],
  ] as const)('raises the minimum %s by the notice and lowers it again', (property, expanded) => {
    const { container } = render(<DataTab datasetId="ds" canEdit expanded={expanded} />);
    const before = root(container).style[property];
    expect(before).toMatch(/^max\(var\(--data-table-floor, 20rem\), /);
    reportNotice(168);
    expect(root(container).style[property]).toBe(before.replace('20rem)', '20rem) + 0.75rem + 168px'));
    reportNotice(0);
    expect(root(container).style[property]).toBe(before);
  });

  it('brings the open cell back into view when a notice moves the rows', () => {
    const scrolled: Element[] = [];
    const original = Element.prototype.scrollIntoView;
    Element.prototype.scrollIntoView = function (options) {
      expect(options).toEqual({ block: 'nearest', inline: 'nearest' });
      scrolled.push(this);
    };
    onTestFinished(() => { Element.prototype.scrollIntoView = original; });
    render(<><DataTab datasetId="ds" canEdit /><button type="button">elsewhere</button></>);
    act(() => screen.getByRole('button', { name: 'elsewhere' }).focus());
    reportNotice(168);
    expect(scrolled).toEqual([]);
    reportNotice(0);
    act(() => screen.getByRole('textbox', { name: 'open cell' }).focus());
    reportNotice(168);
    expect(scrolled).toEqual([screen.getByRole('textbox', { name: 'open cell' })]);
    reportNotice(0);
    expect(scrolled).toHaveLength(1);
  });
});
