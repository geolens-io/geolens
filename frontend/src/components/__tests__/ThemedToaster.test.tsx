import { act, render, waitFor } from '@/test/test-utils';
import { changeTestLanguage } from '@/test/i18n';
import { toast } from 'sonner';
import { ThemedToaster } from '@/components/ThemedToaster';

afterEach(async () => {
  await changeTestLanguage('en');
});

function regionLabel() {
  return document.querySelector('section[aria-label]')?.getAttribute('aria-label');
}

describe('ThemedToaster', () => {
  it('labels the notification region in the active language and keeps the hotkey hint', async () => {
    render(<ThemedToaster />);
    expect(regionLabel()).toMatch(/^Notifications /);

    await act(() => changeTestLanguage('es'));
    expect(regionLabel()).toMatch(/^Notificaciones /);

    await act(() => changeTestLanguage('zh'));
    expect(regionLabel()).toMatch(/^通知 /);
  });

  it('lifts toasts above the map attribution, on mobile too', async () => {
    render(<ThemedToaster />);
    act(() => { toast('Heads up'); });
    await waitFor(() => expect(document.querySelector('[data-sonner-toaster]')).not.toBeNull());
    const style = document.querySelector<HTMLElement>('[data-sonner-toaster]')?.getAttribute('style') ?? '';
    expect(style).toContain('--offset-bottom: max(24px, calc(var(--map-attribution-clearance, 0px) + 12px))');
    expect(style).toContain('--mobile-offset-bottom: max(16px, calc(var(--map-attribution-clearance, 0px) + 12px))');
  });

  it('names the close button in the interface language', async () => {
    await act(() => changeTestLanguage('es'));
    render(<ThemedToaster />);
    act(() => { toast('Heads up', { duration: Infinity }); });
    await waitFor(() => expect(document.querySelector('[data-close-button]')).not.toBeNull());
    expect(document.querySelector('[data-close-button]')).toHaveAttribute('aria-label', 'Cerrar');
  });
});
