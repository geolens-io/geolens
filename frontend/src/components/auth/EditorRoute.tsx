import { Link, Outlet } from 'react-router';
import { useTranslation } from 'react-i18next';
import { Lock } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { ErrorState } from '@/components/layout/ErrorState';
import { LoadingState } from '@/components/layout/LoadingState';
import { UnavailableState } from '@/components/layout/UnavailableState';
import { usePermissions } from '@/hooks/use-permissions';

/** Admits people whose role may upload datasets, as the server reports it. */
export function EditorRoute() {
  const { t } = useTranslation();
  const { permissions, can, isError, refetch } = usePermissions();

  if (!permissions) {
    return isError
      ? <ErrorState message={t('errors.permissionsLoadFailed')} onRetry={() => void refetch()} />
      : <LoadingState />;
  }
  if (!can('upload')) {
    return (
      <UnavailableState
        icon={Lock}
        title={t('errors.uploadForbiddenTitle')}
        body={<p className="text-sm text-muted-foreground">{t('errors.uploadForbidden')}</p>}
        actions={
          <Button asChild>
            <Link to="/">{t('notFound.goHome')}</Link>
          </Button>
        }
      />
    );
  }

  return <Outlet />;
}
