import { render, screen } from '@/test/test-utils';
import { Tabs, TabsList, TabsTrigger } from './tabs';

describe('TabsTrigger', () => {
  it.each(['default', 'line'] as const)('marks the selected tab in forced colors (%s variant)', (variant) => {
    render(
      <Tabs defaultValue="a">
        <TabsList variant={variant}>
          <TabsTrigger value="a">A</TabsTrigger>
          <TabsTrigger value="b">B</TabsTrigger>
        </TabsList>
      </Tabs>,
    );
    expect(screen.getByRole('tab', { name: 'A' })).toHaveClass(
      // Important, so the dark theme's active-tab colours can't win in forced colours.
      'forced-colors:data-[state=active]:bg-[Highlight]!',
      'forced-colors:data-[state=active]:text-[HighlightText]!',
      'forced-colors:data-[state=active]:forced-color-adjust-none',
      // The browser no longer recolours the transparent focus outline here.
      'forced-colors:data-[state=active]:focus-visible:outline-[HighlightText]!',
      'forced-colors:data-[state=active]:focus-visible:-outline-offset-4!',
    );
  });
});

describe('TabsList', () => {
  it('scrolls the strip, not the page, to the selected tab on mount', () => {
    const rect = (left: number) => ({ left }) as DOMRect;
    vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
      return this.getAttribute('role') === 'tab' ? rect(500) : rect(0);
    });
    Object.defineProperty(HTMLElement.prototype, 'clientWidth', { configurable: true, value: 300 });
    Object.defineProperty(HTMLElement.prototype, 'offsetWidth', { configurable: true, value: 100 });
    const pageScroll = vi.spyOn(window, 'scrollTo');

    render(
      <Tabs defaultValue="b">
        <TabsList>
          <TabsTrigger value="a">A</TabsTrigger>
          <TabsTrigger value="b">B</TabsTrigger>
        </TabsList>
      </Tabs>,
    );

    const strip = document.querySelector('[data-slot="tabs-list-scroll"]') as HTMLElement;
    // tab left 500 minus the (300 - 100) / 2 centring slack
    expect(strip.scrollLeft).toBe(400);
    expect(pageScroll).not.toHaveBeenCalled();

    vi.restoreAllMocks();
    delete (HTMLElement.prototype as unknown as Record<string, unknown>).clientWidth;
    delete (HTMLElement.prototype as unknown as Record<string, unknown>).offsetWidth;
  });
});
