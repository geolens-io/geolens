import { fireEvent, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MapToolbar } from '../MapToolbar';
import { usePluginStore } from '@/stores/map-plugin-store';

const mockEnabledPlugins = vi.hoisted(() => ({
  value: null as string[] | null | undefined,
}));

vi.mock('@/hooks/use-settings', () => ({
  useEnabledPlugins: () => ({ data: mockEnabledPlugins.value }),
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (_key: string, options?: { defaultValue?: string }) => options?.defaultValue ?? _key,
  }),
}));

describe('MapToolbar plugin controls', () => {
  beforeEach(() => {
    mockEnabledPlugins.value = null;
    usePluginStore.getState().replace([]);
  });

  it('renders available plugin controls when unrestricted', () => {
    render(<MapToolbar />);

    expect(screen.getByRole('button', { name: 'Pan' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Measure' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Legend' })).toBeInTheDocument();
  });

  it('hides plugin controls disabled by admin settings', () => {
    mockEnabledPlugins.value = [];
    render(<MapToolbar />);

    expect(screen.getByRole('button', { name: 'Pan' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Measure' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Legend' })).toBeNull();
  });

  it('pan control clears stale measurement state', () => {
    mockEnabledPlugins.value = [];
    usePluginStore.getState().open('measurement');
    render(<MapToolbar />);

    fireEvent.click(screen.getByRole('button', { name: 'Pan' }));

    expect(usePluginStore.getState().activePlugins.has('measurement')).toBe(false);
  });

  it('is one vertical toolbar with a single tab stop', () => {
    render(<MapToolbar onTableClick={vi.fn()} />);

    const toolbar = screen.getByRole('toolbar', { name: 'Map tools' });
    expect(toolbar).toHaveAttribute('aria-orientation', 'vertical');
    const tools = within(toolbar).getAllByRole('button');
    expect(tools.map((b) => b.getAttribute('aria-label'))).toEqual(['Pan', 'Measure', 'Legend', 'Table']);
    expect(tools.map((b) => b.tabIndex)).toEqual([0, -1, -1, -1]);
  });

  it('moves between tools with Up, Down, Home and End and keeps the tab stop on the last one', async () => {
    const user = userEvent.setup();
    render(<MapToolbar onTableClick={vi.fn()} tableUnavailableReason="No table here" />);
    const [pan, measure, legend, table] = screen.getAllByRole('button');

    await user.tab();
    expect(pan).toHaveFocus();
    await user.keyboard('{ArrowDown}');
    expect(measure).toHaveFocus();
    await user.keyboard('{ArrowDown}{ArrowDown}');
    // An unavailable tool stays reachable so its reason can be read.
    expect(table).toHaveFocus();
    await user.keyboard('{ArrowDown}');
    expect(pan).toHaveFocus();
    await user.keyboard('{ArrowUp}');
    expect(table).toHaveFocus();
    await user.keyboard('{Home}');
    expect(pan).toHaveFocus();
    await user.keyboard('{End}{ArrowUp}');
    expect(legend).toHaveFocus();
    expect([pan, measure, legend, table].map((b) => b.tabIndex)).toEqual([-1, -1, 0, -1]);

    // Left and Right belong to a horizontal toolbar.
    await user.keyboard('{ArrowRight}');
    expect(legend).toHaveFocus();
  });

  it('keeps the tab stop on the focused tool when plugin tools arrive', async () => {
    const user = userEvent.setup();
    mockEnabledPlugins.value = [];
    const { rerender } = render(<MapToolbar onTableClick={vi.fn()} />);
    screen.getByRole('button', { name: 'Table' }).focus();

    mockEnabledPlugins.value = null;
    rerender(<MapToolbar onTableClick={vi.fn()} />);
    const table = screen.getByRole('button', { name: 'Table' });
    expect(table).toHaveFocus();
    expect(table.tabIndex).toBe(0);

    await user.keyboard('{ArrowDown}');
    expect(screen.getByRole('button', { name: 'Pan' })).toHaveFocus();
  });

  it('marks the Measure and Legend tools as the openers of their panels', () => {
    render(<MapToolbar />);

    expect(screen.getByRole('button', { name: 'Measure' })).toHaveAttribute('data-tool-plugin', 'measurement');
    expect(screen.getByRole('button', { name: 'Legend' })).toHaveAttribute('data-tool-plugin', 'legend');
  });

  it('renders no Table tool unless a handler is given', () => {
    render(<MapToolbar />);

    expect(screen.queryByTestId('toolbar-attribute-table')).toBeNull();
  });

  it('Table tool calls its handler and reflects the open state', () => {
    const onTableClick = vi.fn();
    const { rerender } = render(<MapToolbar onTableClick={onTableClick} />);

    const tool = screen.getByRole('button', { name: 'Table' });
    expect(tool).toHaveAttribute('aria-pressed', 'false');
    fireEvent.click(tool);
    expect(onTableClick).toHaveBeenCalledTimes(1);

    rerender(<MapToolbar onTableClick={onTableClick} tableActive />);
    expect(screen.getByRole('button', { name: 'Table' })).toHaveAttribute('aria-pressed', 'true');
  });

  it('Table tool stays focusable but inert, with its reason, when unavailable', () => {
    const onTableClick = vi.fn();
    render(<MapToolbar onTableClick={onTableClick} tableUnavailableReason="No table here" />);

    const tool = screen.getByRole('button', { name: 'Table' });
    expect(tool).toHaveAttribute('aria-disabled', 'true');
    expect(tool).toHaveAccessibleDescription('No table here');
    fireEvent.click(tool);
    expect(onTableClick).not.toHaveBeenCalled();
  });
});
