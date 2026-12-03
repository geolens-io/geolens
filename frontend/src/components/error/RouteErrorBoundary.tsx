import { useEffect } from 'react';
import { useRouteError, useNavigate } from 'react-router';
import { useTranslation } from 'react-i18next';
import { ErrorState } from '@/components/layout/ErrorState';
import { Button } from '@/components/ui/button';
import { FrameAwareLink } from '@/components/layout/FrameAwareLink';
import { isFramed } from '@/lib/embed-context';
import { pushReportEntry } from '@/lib/report';
import { ErrorReportButton } from './ErrorReportButton';

export function RouteErrorBoundary() {
  const error = useRouteError();
  const navigate = useNavigate();
  const { t } = useTranslation('common');

  // Feed the problem-report buffer like the other boundaries so a
  // route crash doesn't produce an empty report.
  useEffect(() => {
    pushReportEntry({
      severity: 'error',
      source: 'react',
      message:
        error instanceof Error ? error.message || 'Route error' : 'Route error',
      detail: error instanceof Error ? error.stack : String(error),
    });
  }, [error]);

  const framed = isFramed();
  const message =
    error instanceof Error
      ? error.message
      : t('errorBoundary.routeMessage');

  return (
    <div className="flex items-center justify-center p-8">
      <ErrorState
        title={t('errorBoundary.routeTitle')}
        message={message}
        className="max-w-md"
        action={
          <div className="flex flex-wrap gap-2 justify-center">
            {framed ? (
              // A frame shares the host page's history, so going back could
              // navigate the host page. A reload stays in the frame and gets the
              // server's frame headers; home opens outside it.
              <>
                <Button variant="default" size="sm" onClick={() => window.location.reload()}>
                  {t('errorBoundary.appReload')}
                </Button>
                <Button variant="outline" size="sm" asChild>
                  <FrameAwareLink to="/" outsideFrame>
                    {t('errorBoundary.routeGoHome')}
                  </FrameAwareLink>
                </Button>
              </>
            ) : (
              <>
                <Button variant="outline" size="sm" onClick={() => navigate(-1)}>
                  {t('errorBoundary.routeGoBack')}
                </Button>
                <Button variant="default" size="sm" onClick={() => navigate('/')}>
                  {t('errorBoundary.routeGoHome')}
                </Button>
              </>
            )}
            <ErrorReportButton />
          </div>
        }
      />
    </div>
  );
}
