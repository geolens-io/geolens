import { fireEvent, render, screen } from '@testing-library/react';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '../tabs';

describe('TabsList', () => {
  it('applies wrapperClassName around the scroll strip, on a direct child of the Tabs root', () => {
    render(
      <Tabs defaultValue="a">
        <TabsList wrapperClassName="sticky top-14">
          <TabsTrigger value="a">A</TabsTrigger>
        </TabsList>
      </Tabs>,
    );
    const wrapper = screen.getByRole('tablist').parentElement?.parentElement as HTMLElement;
    expect(wrapper).toHaveClass('sticky', 'top-14');
    expect(wrapper.parentElement).toHaveAttribute('data-slot', 'tabs');
  });

  it('fades the strip only on a side that has tabs hidden past it', () => {
    const widths = vi.spyOn(HTMLElement.prototype, 'scrollWidth', 'get').mockReturnValue(300);
    const client = vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(300);
    try {
      render(
        <Tabs defaultValue="a">
          <TabsList>
            <TabsTrigger value="a">A</TabsTrigger>
            <TabsTrigger value="b">B</TabsTrigger>
          </TabsList>
        </Tabs>,
      );
      const strip = screen.getByRole('tablist').parentElement as HTMLElement;
      // jsdom doesn't clamp the offset that centres the selected tab on mount.
      strip.scrollLeft = 0;
      fireEvent.scroll(strip);
      expect(strip.className).not.toContain('mask-image');

      widths.mockReturnValue(500);
      fireEvent.scroll(strip);
      expect(strip).toHaveClass('[mask-image:linear-gradient(to_right,black_calc(100%-2rem),transparent)]');

      strip.scrollLeft = 200;
      fireEvent.scroll(strip);
      expect(strip).toHaveClass('[mask-image:linear-gradient(to_right,transparent,black_2rem)]');
    } finally {
      widths.mockRestore();
      client.mockRestore();
    }
  });
});

it('shows keyboard focus on a tab panel', () => {
  render(
    <Tabs defaultValue="a">
      <TabsContent value="a">Panel</TabsContent>
    </Tabs>,
  );
  const panel = screen.getByRole('tabpanel');
  expect(panel).toHaveClass('focus-visible:outline-2', 'focus-visible:outline-ring');
  expect(panel).not.toHaveClass('outline-none');
});
