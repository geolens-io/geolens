import { useId, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import { LifeBuoy } from 'lucide-react';
import { countDistinctFailures, useReportDialog, useReportEntries } from '@/lib/report';
import { useAuthStore } from '@/stores/auth-store';
import { LiveAnnouncement } from '@/components/ui/live-announcement';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip';
import { ReportProblemWizard } from './ReportProblemWizard';

/**
 * Hosts the report wizard for page controls such as the account menu.
 * Its floating button appears after a captured error, including for
 * anonymous visitors, who can also prepare a report.
 */
export function ReportProblemHost() {
  const descriptionId = useId();
  const entries = useReportEntries();
  const { t } = useTranslation('report');
  const open = useReportDialog((s) => s.open);
  const setOpen = useReportDialog((s) => s.setOpen);
  const sessionEpoch = useAuthStore((s) => s.sessionEpoch);
  const floatingOpener = useRef<{ button: HTMLButtonElement; sessionEpoch: number } | null>(null);

  function restoreFloatingFocus(event: Event) {
    const { open, openedFromFloatingButton } = useReportDialog.getState();
    // The previous sheet can finish closing after another opening.
    if (open) return;
    const opener = floatingOpener.current;
    floatingOpener.current = null;
    if (!openedFromFloatingButton || !opener || opener.sessionEpoch !== useAuthStore.getState().sessionEpoch) return;
    if (!opener.button.isConnected || opener.button.disabled) return;
    event.preventDefault();
    opener.button.focus({ preventScroll: true });
  }

  // Distinct failures, not rows — one unrecovered map error writes
  // both a `maplibre` row and a `console` row, and counting rows would read "2".
  const errorCount = countDistinctFailures(entries);
  const hasErrors = errorCount > 0;
  const badge = errorCount > 9 ? '9+' : String(errorCount);
  const description = hasErrors ? t('button.errors', { count: errorCount }) : '';

  return (
    <>
      {/* Simultaneous live updates can drown out the specific error on the page. */}
      <LiveAnnouncement text={description} trigger={description} delayMs={1000} />
      <span id={descriptionId} hidden>
        {description}
      </span>
      {/* Floating button: only present when something is captured, so the idle
          UI footprint is zero and a real problem still surfaces proactively. */}
      {hasErrors && (
        <Tooltip>
          <TooltipTrigger asChild>
            <span
              // Clear map attribution and the pending edits bar, and move onto the builder rail only when it has room.
              className="fixed bottom-[max(2.5rem,calc(var(--pending-edits-clearance,0px)+0.5rem))] right-4 [@media(min-height:32rem)]:right-[var(--report-button-right,1rem)] z-40 inline-flex"
            >
              <button
                type="button"
                aria-label={t('button.aria')}
                aria-describedby={descriptionId}
                onClick={(event) => {
                  floatingOpener.current = { button: event.currentTarget, sessionEpoch };
                  setOpen(true, 'floating');
                }}
                className="inline-flex size-10 items-center justify-center rounded-full border border-destructive/50 bg-background/90 text-destructive shadow-sm backdrop-blur transition-colors duration-200 hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              >
                <LifeBuoy className="size-5" aria-hidden />
              </button>
              <span
                aria-hidden="true"
                className="pointer-events-none absolute -right-1 -top-1 inline-flex h-4 min-w-4 items-center justify-center rounded-full bg-destructive px-1 text-2xs font-semibold leading-none text-destructive-foreground"
              >
                {badge}
              </span>
            </span>
          </TooltipTrigger>
          <TooltipContent side="left">{t('button.tooltip')}</TooltipContent>
        </Tooltip>
      )}
      {/* Keyed on the session: this host outlives a sign-out, which doesn't
          reload the page, and an unsent draft can name the previous account's
          private data. A token refresh or profile load keeps the session. */}
      <ReportProblemWizard
        key={sessionEpoch}
        open={open}
        onOpenChange={setOpen}
        onCloseAutoFocus={restoreFloatingFocus}
        entries={entries}
      />
    </>
  );
}
