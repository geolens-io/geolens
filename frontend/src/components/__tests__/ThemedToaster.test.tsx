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

  it('lifts toasts above the map attribution and the pending edits bar, on mobile too', async () => {
    render(<ThemedToaster />);
    act(() => { toast('Heads up'); });
    await waitFor(() => expect(document.querySelector('[data-sonner-toaster]')).not.toBeNull());
    const style = document.querySelector<HTMLElement>('[data-sonner-toaster]')?.getAttribute('style') ?? '';
    const clearance = 'calc(max(var(--map-attribution-clearance, 0px), var(--pending-edits-clearance, 0px)) + 12px)';
    expect(style).toContain(`--offset-bottom: max(24px, ${clearance})`);
    expect(style).toContain(`--mobile-offset-bottom: max(16px, ${clearance})`);
  });

  it('names the close button in the interface language', async () => {
    await act(() => changeTestLanguage('es'));
    render(<ThemedToaster />);
    act(() => { toast('Heads up', { duration: Infinity }); });
    await waitFor(() => expect(document.querySelector('[data-close-button]')).not.toBeNull());
    expect(document.querySelector('[data-close-button]')).toHaveAttribute('aria-label', 'Cerrar');
  });
});
