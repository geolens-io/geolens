import { type FormEvent, useState } from 'react';
import { Navigate, useLocation } from 'react-router';
import { useTranslation } from 'react-i18next';
import { KeyRound, Loader2 } from 'lucide-react';
import { toast } from 'sonner';
import { changePassword } from '@/api/auth';
import { ApiError } from '@/api/client';
import { describeFieldErrors } from '@/lib/error-map';
import { useAuth } from '@/hooks/use-auth';
import { useDocumentTitle } from '@/hooks/use-document-title';
import { useSessionRestore } from '@/lib/session-sync';
import { postSignInPath } from '@/lib/post-sign-in-path';
import { useAuthStore } from '@/stores/auth-store';
import { GeoLensLogo } from '@/components/GeoLensLogo';
import { LoadingState } from '@/components/layout/LoadingState';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Label } from '@/components/ui/label';
import { PasswordInput } from '@/components/ui/password-input';

/**
 * Where a user whose password must change lands after signing in, and the only
 * page they can reach until they change it. The server ends every session on
 * a change, so the page signs back in with the new password.
 */
export function ChangePasswordPage() {
  const { t } = useTranslation('auth');
  useDocumentTitle(t('common:pageTitle.changePassword'));
  const location = useLocation();
  const from = (location.state as { from?: string } | null)?.from;
  const token = useAuthStore((s) => s.token);
  const restoring = useSessionRestore((s) => s.restoring);
  const { user, login, logout, profileFailed, retryProfile } = useAuth();
  const [error, setError] = useState<string | null>(null);
  // The server refused the new password itself, so only that field is marked.
  const [newRefused, setNewRefused] = useState(false);
  const [working, setWorking] = useState(false);

  if (!token) {
    if (restoring) return <LoadingState />;
    return <Navigate to="/login" replace />;
  }
  if (!user) {
    if (!profileFailed) return <LoadingState />;
    // The session stays: a profile that failed to load says nothing about it.
    return (
      <main className="flex min-h-screen flex-col items-center justify-center gap-6 bg-background px-4 py-8">
        <GeoLensLogo size="lg" className="justify-center" />
        <Card className="w-full max-w-sm">
          <CardHeader className="items-center text-center">
            <CardTitle level={1} className="text-xl">
              {t('changePassword.title')}
            </CardTitle>
            <CardDescription role="alert">{t('changePassword.profileFailed')}</CardDescription>
          </CardHeader>
          <CardContent className="flex flex-col gap-3.5">
            <Button type="button" onClick={retryProfile} className="h-10 w-full font-semibold">
              {t('changePassword.retry')}
            </Button>
            <Button type="button" variant="ghost" onClick={() => void logout()}>
              {t('changePassword.signOut')}
            </Button>
          </CardContent>
        </Card>
      </main>
    );
  }
  if (!user.must_change_password) return <Navigate to={postSignInPath(from)} replace />;
  const username = user.username;

  async function handleSubmit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const form = new FormData(e.currentTarget);
    const current = String(form.get('current-password') ?? '');
    const next = String(form.get('new-password') ?? '');
    if (next !== String(form.get('confirm-password') ?? '')) {
      setError(t('changePassword.mismatch'));
      document.getElementById('confirm-password')?.focus();
      return;
    }
    setError(null);
    setNewRefused(false);
    setWorking(true);
    const epoch = useAuthStore.getState().sessionEpoch;
    const sessionMoved = () => useAuthStore.getState().sessionEpoch !== epoch;
    try {
      await changePassword(current, next);
    } catch (err) {
      const refused = describeFieldErrors(err instanceof ApiError ? err.fieldErrors : undefined, {
        new_password: t('changePassword.newPassword'),
      }).fields.new_password;
      setError(refused ?? (err instanceof Error ? err.message : t('changePassword.failed')));
      setNewRefused(Boolean(refused));
      if (refused) document.getElementById('new-password')?.focus();
      setWorking(false);
      return;
    }
    if (sessionMoved()) {
      // Another tab signed in or out meanwhile; signing in here would replace it.
      toast.success(t('changePassword.signInAgain'));
      setWorking(false);
      return;
    }
    try {
      // A signed-in session with the requirement lifted renders the redirect above.
      // Passing the epoch makes a sign-in that another tab overtook revoke itself.
      if ((await login(username, next, epoch)) === 'current') {
        toast.success(t('changePassword.success'));
      } else {
        toast.success(t('changePassword.signInAgain'));
      }
    } catch {
      if (!sessionMoved()) useAuthStore.getState().logout();
      toast.success(t('changePassword.signInAgain'));
    } finally {
      setWorking(false);
    }
  }

  const describedBy = error ? 'change-password-error' : undefined;
  const othersInvalid = error && !newRefused ? true : undefined;

  return (
    <main className="flex min-h-screen flex-col items-center justify-center gap-6 bg-background px-4 py-8">
      <GeoLensLogo size="lg" className="justify-center" />
      <Card className="w-full max-w-sm">
        <CardHeader className="items-center text-center">
          <KeyRound className="text-primary mb-2 h-10 w-10" aria-hidden="true" />
          <CardTitle level={1} className="text-xl">
            {t('changePassword.title')}
          </CardTitle>
          <CardDescription>{t('changePassword.description', { username })}</CardDescription>
        </CardHeader>
        <CardContent>
          <form onSubmit={handleSubmit} className="flex flex-col gap-3.5">
            {/* Lets a password manager file the new password under the right account. */}
            <input type="hidden" name="username" autoComplete="username" value={username} readOnly />
            <div className="flex flex-col gap-1.5">
              <Label htmlFor="current-password" className="text-xs">
                {t('changePassword.currentPassword')}
              </Label>
              <PasswordInput
                id="current-password"
                name="current-password"
                required
                autoComplete="current-password"
                className="h-10"
                aria-invalid={othersInvalid}
                aria-describedby={othersInvalid && describedBy}
              />
            </div>
            <div className="flex flex-col gap-1.5">
              <Label htmlFor="new-password" className="text-xs">
                {t('changePassword.newPassword')}
              </Label>
              <PasswordInput
                id="new-password"
                name="new-password"
                required
                autoComplete="new-password"
                className="h-10"
                aria-invalid={error ? true : undefined}
                aria-describedby={['new-password-hint', describedBy].filter(Boolean).join(' ')}
              />
              <p id="new-password-hint" className="text-xs text-muted-foreground">
                {t('passwordRequirement')}
              </p>
            </div>
            <div className="flex flex-col gap-1.5">
              <Label htmlFor="confirm-password" className="text-xs">
                {t('changePassword.confirmPassword')}
              </Label>
              <PasswordInput
                id="confirm-password"
                name="confirm-password"
                required
                autoComplete="new-password"
                className="h-10"
                aria-invalid={othersInvalid}
                aria-describedby={othersInvalid && describedBy}
              />
            </div>
            {error && (
              <p id="change-password-error" role="alert" className="text-sm text-destructive">
                {error}
              </p>
            )}
            <Button type="submit" disabled={working} className="h-10 w-full font-semibold">
              {working && <Loader2 className="size-4 animate-spin" aria-hidden="true" />}
              {working ? t('changePassword.working') : t('changePassword.submit')}
            </Button>
            <Button type="button" variant="ghost" onClick={() => void logout()} disabled={working}>
              {t('changePassword.signOut')}
            </Button>
          </form>
        </CardContent>
      </Card>
    </main>
  );
}
