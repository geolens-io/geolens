import { Link, Outlet } from 'react-router';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { useDocumentTitle } from '@/hooks/use-document-title';
import { useAuthStore } from '@/stores/auth-store';

export function EditorRoute() {
  const { t } = useTranslation();
  const isEditor = useAuthStore((s) => s.isEditor());
  useDocumentTitle(isEditor ? null : t('errors.forbiddenEditor'));

  if (!isEditor) {
    return (
      <div className="flex flex-col items-center justify-center py-24">
        <h1 className="text-4xl font-bold">{t('errors.forbidden')}</h1>
        <p className="mt-2 text-muted-foreground">
          {t('errors.forbiddenEditor')}
        </p>
        <Button variant="outline" className="mt-6" asChild>
          <Link to="/">{t('viewer.browseCatalog')}</Link>
        </Button>
      </div>
    );
  }

  return <Outlet />;
}
