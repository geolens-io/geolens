import { useId } from 'react';
import { useTranslation } from 'react-i18next';
import { LifeBuoy } from 'lucide-react';
import { countDistinctFailures, useReportDialog, useReportEntries } from '@/lib/report';
import { useAuthStore } from '@/stores/auth-store';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip';
import { ReportProblemWizard } from './ReportProblemWizard';

/**
 * App-wide host for the in-app problem reporter. Owns the report wizard, which
 * is opened from two entry points:
 *   - the user-menu "Report a problem" item (always available — see Navbar), and
 *   - a floating button that appears ONLY once errors are captured, surfacing a
 *     count badge so a user notices a problem the moment it happens.
 *
 * Available to everyone, signed in or not. Capture runs app-wide via
 * initReportCapture() (main.tsx); this only owns the affordance + wizard.
 * Nothing in the wizard needs a GeoLens session (its output is a prefilled
 * GitHub issue), so an anonymous visitor who hits a broken map can still tell
 * someone.
 */
export function ReportProblemHost() {
  const statusId = useId();
  const entries = useReportEntries();
  const { t } = useTranslation('report');
  const open = useReportDialog((s) => s.open);
  const setOpen = useReportDialog((s) => s.setOpen);
  const sessionEpoch = useAuthStore((s) => s.sessionEpoch);

  // Distinct failures, not rows — one unrecovered map error writes
  // both a `maplibre` row and a `console` row, and counting rows would read "2".
  const errorCount = countDistinctFailures(entries);
  const hasErrors = errorCount > 0;
  const badge = errorCount > 9 ? '9+' : String(errorCount);

  return (
    <>
      <span id={statusId} role="status" aria-atomic="true" className="sr-only">
        {hasErrors && t('button.errors', { count: errorCount })}
      </span>
      {/* Floating button: only present when something is captured, so the idle
          UI footprint is zero and a real problem still surfaces proactively. */}
      {hasErrors && (
        <Tooltip>
          <TooltipTrigger asChild>
            <span
              // Clear map attribution and move onto the builder rail only when it has room.
              className="fixed bottom-10 right-4 [@media(min-height:32rem)]:right-[var(--report-button-right,1rem)] z-40 inline-flex"
            >
              <button
                type="button"
                aria-label={t('button.aria')}
                aria-describedby={statusId}
                onClick={() => setOpen(true)}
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
      <ReportProblemWizard key={sessionEpoch} open={open} onOpenChange={setOpen} entries={entries} />
    </>
  );
}
