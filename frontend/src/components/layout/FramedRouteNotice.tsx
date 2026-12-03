import { ExternalLink } from 'lucide-react';
import { useLocation, useNavigate } from 'react-router';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { embedEntryUrl, isEmbedViewerUrl } from '@/lib/embed-context';
import { FrameAwareLink } from './FrameAwareLink';

/**
 * Shown in place of an app page that a framed embed navigated to. The reader
 * goes back to the embed inside the frame, or opens the page in a new tab,
 * which a frame sandboxed without `allow-popups` blocks.
 */
export function FramedRouteNotice({ mustChangePassword }: { mustChangePassword: boolean }) {
  const { t } = useTranslation('common');
  const { pathname, search, hash } = useLocation();
  const navigate = useNavigate();
  const entry = embedEntryUrl();
  // The app sends a session that must change its password from any page but an
  // embed viewer to the password page, so going back there would land here again.
  const entryUrl = entry !== null && (!mustChangePassword || isEmbedViewerUrl(entry)) ? entry : null;
  // A leading `//` would make the href protocol-relative, pointing at another host.
  const to = `${pathname.replace(/^\/+/, '/')}${search}${hash}`;
  return (
    <main className="flex min-h-dvh items-center justify-center p-6">
      <div role="alert" className="flex max-w-md flex-col items-center gap-3 rounded-lg border bg-background p-6 text-center">
        <h1 className="text-lg font-semibold">{t('framedRoute.title')}</h1>
        <p className="text-sm text-muted-foreground">{t('framedRoute.description')}</p>
        <div className="flex flex-wrap items-center justify-center gap-2">
          {entryUrl !== null && (
            // Replace, not back: the frame shares the host page's history.
            <Button size="sm" onClick={() => navigate(entryUrl, { replace: true })}>
              {t('framedRoute.back')}
            </Button>
          )}
          <Button asChild size="sm" variant={entryUrl !== null ? 'outline' : 'default'}>
            <FrameAwareLink to={to} outsideFrame>
              <ExternalLink className="me-2 size-4" aria-hidden="true" />
              {t('framedRoute.open')}
            </FrameAwareLink>
          </Button>
        </div>
      </div>
    </main>
  );
}
