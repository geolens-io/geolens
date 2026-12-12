import { describe, it, expect, beforeEach } from 'vitest';
import { act, render, screen, fireEvent } from '@/test/test-utils';
import { ReportProblemHost } from '../ReportProblemHost';
import { useAuthStore } from '@/stores/auth-store';
import { clearReportEntries, pushReportEntry, useReportDialog } from '@/lib/report';

function signIn() {
  useAuthStore.setState({ token: 'tok', refreshToken: 'r', expiresAt: Date.now() + 1_000_000, user: null });
}

beforeEach(() => {
  clearReportEntries();
  useReportDialog.setState({ open: false });
  useAuthStore.setState({ token: null, refreshToken: null, expiresAt: null, user: null });
});

describe('ReportProblemHost', () => {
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
    expect(button).toHaveClass('[@media(min-height:32rem)]:right-[var(--report-button-right,1rem)]');
  });

  it('keeps its corner in a window too short for the builder rail to hold it', async () => {
    render(<ReportProblemHost />);
    pushReportEntry({ severity: 'error', source: 'console', message: 'boom' });
    const button = await screen.findByRole('button', { name: /report a problem/i });
    expect(button).toHaveClass('right-4');
    expect(button).not.toHaveClass('right-[var(--report-button-right,1rem)]');
  });

  it('opens the wizard from the floating button', async () => {
    signIn();
    render(<ReportProblemHost />);
    pushReportEntry({ severity: 'error', source: 'console', message: 'boom' });
    fireEvent.click(await screen.findByRole('button', { name: /report a problem/i }));
    expect(await screen.findByText('What happened?')).toBeInTheDocument();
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
