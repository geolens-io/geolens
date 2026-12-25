import { render, screen } from '@/test/test-utils';
import userEvent from '@testing-library/user-event';
import { BasemapToggle } from '../BasemapToggle';

const mockBasemaps = [
  { id: 'positron', label: 'Positron', url: 'https://example.com/positron', enabled: true, is_preset: true },
  { id: 'dark', label: 'Dark', url: 'https://example.com/dark', enabled: true, is_preset: true },
  { id: 'satellite', label: 'Satellite', url: 'https://example.com/sat', enabled: true, is_preset: true },
  { id: 'disabled-one', label: 'Disabled', url: 'https://example.com/x', enabled: false, is_preset: true },
];

const mockUseBasemaps = vi.fn((..._args: unknown[]) => ({ data: mockBasemaps }));

vi.mock('@/hooks/use-settings', () => ({
  useBasemaps: (...args: unknown[]) => mockUseBasemaps(...args),
}));

vi.mock('@/lib/basemap-utils', () => ({
  basemapThumbnail: vi.fn((id: string) => `/thumbs/${id}.png`),
}));

describe('BasemapToggle', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockUseBasemaps.mockReturnValue({ data: mockBasemaps });
  });

  it('renders trigger button with current basemap thumbnail', () => {
    render(<BasemapToggle value="positron" onChange={vi.fn()} />);

    const button = screen.getByRole('button', { name: 'Change basemap' });
    expect(button).toBeInTheDocument();

    // The trigger thumbnail is decorative (alt=""); the
    // button's aria-label names the control. Query the img via the DOM.
    const img = button.querySelector('img')!;
    expect(img).toHaveAttribute('src', '/thumbs/positron.png');
    expect(img).toHaveAttribute('alt', '');
  });

  it('sizes the trigger 44 px on phones and 64 px from sm, with a layers badge and a visible border', () => {
    render(<BasemapToggle value="dark" onChange={vi.fn()} />);

    const button = screen.getByRole('button', { name: 'Change basemap' });
    expect(button.querySelector('img')).toHaveClass('size-11', 'sm:size-16');
    expect(button.querySelector('svg')).toBeInTheDocument();
    expect(button).toHaveClass('border-foreground/70');
    expect(button).not.toHaveClass('border-background');
    expect(button).toHaveAttribute('aria-expanded', 'false');
  });

  it('returns null when only one basemap is enabled', () => {
    const singleBasemap = [{ id: 'positron', label: 'Positron', url: '', enabled: true, is_preset: true }];
    mockUseBasemaps.mockReturnValue({ data: singleBasemap });

    const { container } = render(<BasemapToggle value="positron" onChange={vi.fn()} />);
    expect(container.firstChild).toBeNull();
  });

  it('opens popover on click and shows enabled basemaps', async () => {
    const user = userEvent.setup();
    render(<BasemapToggle value="positron" onChange={vi.fn()} />);

    await user.click(screen.getByRole('button', { name: 'Change basemap' }));

    // Should show 3 enabled basemaps (not the disabled one)
    expect(screen.getByText('Positron')).toBeInTheDocument();
    expect(screen.getByText('Dark')).toBeInTheDocument();
    expect(screen.getByText('Satellite')).toBeInTheDocument();
    expect(screen.queryByText('Disabled')).not.toBeInTheDocument();
  });

  it('goes above the legend only while the menu is open', async () => {
    const user = userEvent.setup();
    const { container } = render(<BasemapToggle value="positron" onChange={vi.fn()} className="absolute z-10" />);
    expect(container.firstChild).toHaveClass('z-10');

    await user.click(screen.getByRole('button', { name: 'Change basemap' }));
    expect(container.firstChild).toHaveClass('z-30');
    expect(container.firstChild).not.toHaveClass('z-10');
  });

  it('calls onChange and closes popover on basemap selection', async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<BasemapToggle value="positron" onChange={onChange} />);

    await user.click(screen.getByRole('button', { name: 'Change basemap' }));
    await user.click(screen.getByRole('button', { name: 'Dark' }));

    expect(onChange).toHaveBeenCalledWith('dark');
    // Popover should close — other basemap labels should disappear
    expect(screen.queryByText('Satellite')).not.toBeInTheDocument();
  });
});

// Disclosure semantics tests
describe('BasemapToggle — disclosure semantics (GLUX-008)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockUseBasemaps.mockReturnValue({ data: mockBasemaps });
  });

  it('trigger exposes aria-expanded=false initially', () => {
    render(<BasemapToggle value="positron" onChange={vi.fn()} />);
    const trigger = screen.getByRole('button', { name: 'Change basemap' });
    expect(trigger).toHaveAttribute('aria-expanded', 'false');
  });

  it('trigger exposes aria-expanded=true after opening', async () => {
    const user = userEvent.setup();
    render(<BasemapToggle value="positron" onChange={vi.fn()} />);
    const trigger = screen.getByRole('button', { name: 'Change basemap' });

    await user.click(trigger);

    expect(trigger).toHaveAttribute('aria-expanded', 'true');
  });

  it('aria-controls resolves to the rendered popover element', async () => {
    const user = userEvent.setup();
    render(<BasemapToggle value="positron" onChange={vi.fn()} />);
    const trigger = screen.getByRole('button', { name: 'Change basemap' });

    await user.click(trigger);

    const controlsId = trigger.getAttribute('aria-controls');
    expect(controlsId).toBeTruthy();
    const popover = document.getElementById(controlsId!);
    expect(popover).toBeInTheDocument();
  });

  it('active option carries aria-current matching value', async () => {
    const user = userEvent.setup();
    render(<BasemapToggle value="dark" onChange={vi.fn()} />);

    await user.click(screen.getByRole('button', { name: 'Change basemap' }));

    const activeOption = screen.getByRole('button', { name: 'Dark' });
    const inactiveOption = screen.getByRole('button', { name: 'Positron' });

    expect(activeOption).toHaveAttribute('aria-current', 'true');
    expect(inactiveOption).not.toHaveAttribute('aria-current');
  });

  it('Escape closes the popover', async () => {
    const user = userEvent.setup();
    render(<BasemapToggle value="positron" onChange={vi.fn()} />);

    await user.click(screen.getByRole('button', { name: 'Change basemap' }));
    // Confirm popover is open
    expect(screen.getByText('Dark')).toBeInTheDocument();

    await user.keyboard('{Escape}');

    // Options should be gone
    expect(screen.queryByText('Dark')).not.toBeInTheDocument();
  });

  it('closes when focus leaves the picker', async () => {
    const user = userEvent.setup();
    render(
      <>
        <BasemapToggle value="positron" onChange={vi.fn()} />
        <button type="button">outside</button>
      </>,
    );
    await user.click(screen.getByRole('button', { name: 'Change basemap' }));
    expect(screen.getByText('Dark')).toBeInTheDocument();

    await user.tab();
    await user.tab();
    await user.tab();
    await user.tab();

    expect(screen.queryByText('Dark')).not.toBeInTheDocument();
  });

  it('Escape closes popover and returns focus to trigger', async () => {
    const user = userEvent.setup();
    render(<BasemapToggle value="positron" onChange={vi.fn()} />);
    const trigger = screen.getByRole('button', { name: 'Change basemap' });

    await user.click(trigger);
    await user.keyboard('{Escape}');

    expect(document.activeElement).toBe(trigger);
  });

  it('selecting an option returns focus to trigger', async () => {
    const user = userEvent.setup();
    render(<BasemapToggle value="positron" onChange={vi.fn()} />);
    const trigger = screen.getByRole('button', { name: 'Change basemap' });

    await user.click(trigger);
    await user.click(screen.getByRole('button', { name: 'Dark' }));

    expect(document.activeElement).toBe(trigger);
  });
});
