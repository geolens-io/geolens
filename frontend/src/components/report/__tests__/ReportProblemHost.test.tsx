import { QueryClient } from '@tanstack/react-query';
import userEvent from '@testing-library/user-event';
import { changeTestLanguage } from '@/test/i18n';
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { act, render, screen, fireEvent, waitFor } from '@/test/test-utils';
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from '@/components/ui/dropdown-menu';
import { ReportProblemHost } from '../ReportProblemHost';
import { wireAuthCacheReset } from '@/lib/auth-cache-reset';
import { SIGNED_OUT, useAuthStore } from '@/stores/auth-store';
import { clearReportEntries, pushReportEntry, useReportDialog } from '@/lib/report';

function signIn() {
  useAuthStore.getState().setAuth('tok', 'r', 900, null);
}

beforeEach(() => {
  clearReportEntries();
  useReportDialog.setState({ open: false });
  useAuthStore.setState(SIGNED_OUT);
  return wireAuthCacheReset(new QueryClient());
});

afterEach(() => {
  vi.useRealTimers();
});

function advanceTime(ms: number) {
  act(() => {
    // test-wait: exercise the report count's debounce without waiting in real time.
    vi.advanceTimersByTime(ms);
  });
}

describe('ReportProblemHost', () => {
  it('leaves room for the specific failure before announcing only the latest count', () => {
    vi.useFakeTimers();
    render(<ReportProblemHost />);
    act(() => pushReportEntry({ severity: 'error', source: 'network', message: 'Search failed' }));
    const status = screen.getByRole('status');
    advanceTime(600);
    expect(status).toBeEmptyDOMElement();

    act(() => pushReportEntry({ severity: 'error', source: 'network', message: 'Tiles failed' }));
    advanceTime(600);
    expect(status).toBeEmptyDOMElement();
    advanceTime(400);
    expect(status).toHaveTextContent('2 errors detected');
  });

  it('removes the announced count and cancels pending updates when reports are cleared', () => {
    vi.useFakeTimers();
    render(<ReportProblemHost />);
    act(() => pushReportEntry({ severity: 'error', source: 'network', message: 'Search failed' }));
    advanceTime(1000);
    expect(screen.getByRole('status')).toHaveTextContent('1 error detected');
    act(() => pushReportEntry({ severity: 'error', source: 'network', message: 'Tiles failed' }));
    expect(screen.getByRole('status')).toBeEmptyDOMElement();
    act(() => clearReportEntries());
    expect(screen.getByRole('status')).toBeEmptyDOMElement();
    advanceTime(1000);
    expect(screen.getByRole('status')).toBeEmptyDOMElement();
  });

  it('cancels a pending count when the session ends before the profile loads', () => {
    vi.useFakeTimers();
    signIn();
    render(<ReportProblemHost />);
    act(() => pushReportEntry({ severity: 'error', source: 'network', message: 'Search failed' }));
    expect(screen.getByRole('button', { name: 'Report a problem' })).toBeVisible();
    act(() => useAuthStore.getState().logout());
    expect(screen.queryByRole('button', { name: 'Report a problem' })).toBeNull();
    advanceTime(1000);
    expect(screen.getByRole('status')).toBeEmptyDOMElement();
  });

  it('shows no floating button for an anonymous visitor with no errors', () => {
    render(<ReportProblemHost />);
    expect(screen.queryByRole('button', { name: /report a problem/i })).toBeNull();
  });

  it('surfaces the floating button to an anonymous visitor once an error is captured', async () => {
    render(<ReportProblemHost />);
    pushReportEntry({ severity: 'error', source: 'console', message: 'anon-visible failure' });
    expect(await screen.findByRole('button', { name: /report a problem/i })).toBeInTheDocument();
  });

  it('shows no floating button when authenticated and idle (no errors)', () => {
    signIn();
    render(<ReportProblemHost />);
    expect(screen.queryByRole('button', { name: /report a problem/i })).toBeNull();
  });

  it('shows the floating button with a count badge once errors are captured', async () => {
    signIn();
    render(<ReportProblemHost />);
    pushReportEntry({ severity: 'error', source: 'console', message: 'boom' });
    expect(await screen.findByRole('button', { name: /report a problem/i })).toBeInTheDocument();
    expect(screen.getByText('1')).toBeInTheDocument();
  });

  // The badge counts distinct failures. An unrecovered tile error
  // writes both a `maplibre` row (which carries the sourceId) and a `console`
  // row from logUnhandledMapError, so counting rows would read "2" for one
  // failure.
  it('counts one failure for the maplibre + console pair a 5xx tile writes', async () => {
    signIn();
    render(<ReportProblemHost />);
    pushReportEntry({
      severity: 'error',
      source: 'maplibre',
      message: 'AJAXError: Internal Server Error (500)',
      detail: 'source: dataset-abc',
    });
    pushReportEntry({
      severity: 'error',
      source: 'console',
      message: 'AJAXError: Internal Server Error (500)',
    });

    const button = await screen.findByRole('button', { name: /report a problem/i });
    expect(button).toBeInTheDocument();
    expect(screen.getByText('1')).toBeInTheDocument();
  });

  it('takes its right offset from the page it floats over', async () => {
    render(<ReportProblemHost />);
    pushReportEntry({ severity: 'error', source: 'console', message: 'boom' });
    const button = await screen.findByRole('button', { name: /report a problem/i });
    expect(button.parentElement).toHaveClass('[@media(min-height:32rem)]:right-[var(--report-button-right,1rem)]');
  });

  it('stays above the pending edits bar', async () => {
    render(<ReportProblemHost />);
    pushReportEntry({ severity: 'error', source: 'console', message: 'boom' });
    const button = await screen.findByRole('button', { name: /report a problem/i });
    expect(button.parentElement).toHaveClass('bottom-[max(2.5rem,calc(var(--pending-edits-clearance,0px)+0.5rem))]');
  });

  it('keeps its corner in a window too short for the builder rail to hold it', async () => {
    render(<ReportProblemHost />);
    pushReportEntry({ severity: 'error', source: 'console', message: 'boom' });
    const button = await screen.findByRole('button', { name: /report a problem/i });
    expect(button.parentElement).toHaveClass('right-4');
    expect(button.parentElement).not.toHaveClass('right-[var(--report-button-right,1rem)]');
  });

  it('opens the wizard from the floating button', async () => {
    signIn();
    render(<ReportProblemHost />);
    pushReportEntry({ severity: 'error', source: 'console', message: 'boom' });
    fireEvent.click(await screen.findByRole('button', { name: /report a problem/i }));
    expect(await screen.findByText('What happened?')).toBeInTheDocument();
  });

  it('returns focus to the floating button when a keyboard-opened report closes', async () => {
    const user = userEvent.setup();
    render(<ReportProblemHost />);
    act(() => pushReportEntry({ severity: 'error', source: 'maplibre', message: 'Failed to load tiles' }));
    await user.tab();
    const button = screen.getByRole('button', { name: 'Report a problem' });
    expect(button).toHaveFocus();
    expect(button).toHaveAccessibleDescription('1 error detected');
    await user.keyboard('{Enter}');
    const dialog = await screen.findByRole('dialog');
    expect(dialog.contains(document.activeElement)).toBe(true);

    await user.keyboard('{Escape}');
    await waitFor(() => expect(button).toHaveFocus());
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('leaves floating-button focus alone when the account menu opened the wizard', async () => {
    const user = userEvent.setup();
    render(
      <>
        <DropdownMenu>
          <DropdownMenuTrigger>Account</DropdownMenuTrigger>
          <DropdownMenuContent>
            <DropdownMenuItem onClick={useReportDialog.getState().openReport}>Report from account menu</DropdownMenuItem>
          </DropdownMenuContent>
        </DropdownMenu>
        <ReportProblemHost />
      </>,
    );
    act(() => pushReportEntry({ severity: 'error', source: 'maplibre', message: 'Failed to load tiles' }));
    const floating = screen.getByRole('button', { name: 'Report a problem' });
    await user.click(floating);
    await screen.findByRole('dialog');
    await user.keyboard('{Escape}');

    await user.click(screen.getByRole('button', { name: 'Account' }));
    await user.click(screen.getByRole('menuitem', { name: 'Report from account menu' }));
    await screen.findByRole('dialog');
    await user.keyboard('{Escape}');
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(floating).not.toHaveFocus();
  });

  it('does not focus a replacement button after the floating opener disappears', async () => {
    const user = userEvent.setup();
    render(<ReportProblemHost />);
    act(() => pushReportEntry({ severity: 'error', source: 'maplibre', message: 'Failed to load tiles' }));
    const floating = screen.getByRole('button', { name: 'Report a problem' });
    await user.click(floating);
    await screen.findByRole('dialog');
    act(() => clearReportEntries());
    expect(floating).not.toBeInTheDocument();
    act(() => pushReportEntry({ severity: 'error', source: 'maplibre', message: 'Failed again' }));

    await user.keyboard('{Escape}');
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Report a problem' })).not.toHaveFocus();
  });

  it('does not restore floating focus when another entry point reopens the sheet as it closes', async () => {
    const user = userEvent.setup();
    render(<ReportProblemHost />);
    act(() => pushReportEntry({ severity: 'error', source: 'maplibre', message: 'Failed to load tiles' }));
    const floating = screen.getByRole('button', { name: 'Report a problem' });
    await user.click(floating);
    await screen.findByRole('dialog');
    act(() => {
      useReportDialog.getState().closeReport();
      useReportDialog.getState().openReport();
    });

    await user.keyboard('{Escape}');
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(floating).not.toHaveFocus();
  });

  it('does not restore floating-button focus after the opener signed out', async () => {
    const user = userEvent.setup();
    act(() => useAuthStore.getState().setAuth('tok-a', 'r', 900, null));
    render(<ReportProblemHost />);
    act(() => pushReportEntry({ severity: 'error', source: 'maplibre', message: 'Failed to load tiles' }));
    const floating = screen.getByRole('button', { name: 'Report a problem' });
    await user.click(floating);
    await screen.findByRole('dialog');

    act(() => useAuthStore.getState().logout());
    await user.keyboard('{Escape}');
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(floating).not.toHaveFocus();
  });

  it('opens the wizard via the shared store (user-menu entry point) with no errors', async () => {
    signIn();
    render(<ReportProblemHost />);
    useReportDialog.getState().openReport();
    expect(await screen.findByText('What happened?')).toBeInTheDocument();
  });

  function typeDraft(text: string) {
    act(() => useReportDialog.getState().openReport());
    fireEvent.change(screen.getByLabelText(/what went wrong\?/i), { target: { value: text } });
    act(() => useReportDialog.getState().closeReport());
  }

  function reopenedDraft() {
    act(() => useReportDialog.getState().openReport());
    return screen.getByLabelText(/what went wrong\?/i);
  }

  it('starts the next account on a clean report after a sign-out in the same tab', () => {
    act(() => useAuthStore.getState().setAuth('tok-a', 'r', 900, { id: 'user-a' } as never));
    render(<ReportProblemHost />);
    typeDraft('Private parcels layer went blank');

    act(() => useAuthStore.getState().logout());
    act(() => useAuthStore.getState().setAuth('tok-b', 'r', 900, { id: 'user-b' } as never));

    expect(reopenedDraft()).toHaveValue('');
  });

  it('drops the draft of a session whose profile never loaded when it signs out', () => {
    act(() => useAuthStore.getState().setAuth('tok-a', 'r', 900, null));
    render(<ReportProblemHost />);
    typeDraft('Private parcels layer went blank');

    act(() => useAuthStore.getState().logout());

    expect(reopenedDraft()).toHaveValue('');
  });

  it('keeps the draft through a profile load and a token refresh', () => {
    act(() => useAuthStore.getState().setAuth('tok-a', 'r', 900, null));
    render(<ReportProblemHost />);
    typeDraft('The map went blank');

    act(() => useAuthStore.setState({ user: { id: 'user-a' } as never }));
    act(() => useAuthStore.getState().setTokens('tok-a2', 'r2', 900));

    expect(reopenedDraft()).toHaveValue('The map went blank');
  });
});

it.each([
  ['en', 'Report a problem', '1 error detected', '2 errors detected', '10 errors detected'],
  ['es', 'Informar de un problema', '1 error detectado', '2 errores detectados', '10 errores detectados'],
  ['fr', 'Signaler un problème', '1 erreur détectée', '2 erreurs détectées', '10 erreurs détectées'],
  ['de', 'Ein Problem melden', '1 Fehler erkannt', '2 Fehler erkannt', '10 Fehler erkannt'],
  ['zh', '报告问题', '检测到 1 个错误', '检测到 2 个错误', '检测到 10 个错误'],
] as const)('announces distinct failures in %s even past the badge cap', async (lng, action, one, two, ten) => {
  await changeTestLanguage(lng);
  vi.useFakeTimers();
  render(<ReportProblemHost />);
  const status = screen.getByRole('status');
  let count = 0;
  for (const [total, badge, description] of [[1, '1', one], [2, '2', two], [10, '9+', ten]] as const) {
    act(() => {
      while (count < total) {
        pushReportEntry({ severity: 'error', source: 'maplibre', message: `Missing tile ${++count}` });
      }
    });
    expect(screen.getByText(badge)).toBeVisible();
    expect(screen.getByRole('button', { name: action })).toHaveAccessibleDescription(description);
    expect(status).toBeEmptyDOMElement();
    advanceTime(1000);
    expect(status).toHaveTextContent(description);
  }
});
