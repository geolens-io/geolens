import { type FormEvent, useEffect, useState } from 'react';
import { Link } from 'react-router';
import { useTranslation } from 'react-i18next';
import { Loader2 } from 'lucide-react';
import { registerUser } from '@/api/auth';
import { ApiError } from '@/api/client';
import { classifyApiError, describeFieldErrors } from '@/lib/error-map';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { PasswordInput } from '@/components/ui/password-input';
import { Label } from '@/components/ui/label';
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from '@/components/ui/card';
import { useBranding } from '@/hooks/use-settings';
import { isSafeHttpUrl } from '@/lib/safe-http-url';

interface RegisterFormProps {
  onSuccess: (
    email: string,
    nextStep?: 'verify_email' | 'await_approval',
  ) => void;
}

export function RegisterForm({ onSuccess }: RegisterFormProps) {
  const [username, setUsername] = useState('');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState<Error | null>(null);
  const [loading, setLoading] = useState(false);
  const { t } = useTranslation('auth');
  const { data: branding } = useBranding();
  const privacyUrl = branding?.privacy_url;

  async function handleSubmit(e: FormEvent) {
    e.preventDefault();
    setError(null);
    setLoading(true);

    try {
      const result = await registerUser({ username, email, password });
      onSuccess(email, result.next_step ?? undefined);
    } catch (err) {
      setError(err instanceof Error ? err : new Error(t('registrationFailed')));
    } finally {
      setLoading(false);
    }
  }

  const labels: Record<string, string> = {
    username: t('username'),
    email: t('email'),
    password: t('password'),
  };
  const refusal = error instanceof ApiError ? error : undefined;
  // The server names no field when it refuses the email address's domain.
  const domainRefused =
    refusal && classifyApiError(refusal.body, refusal.status).key === 'errors.emailDomainNotAllowed';
  const { fields: refused, unmatched } = domainRefused
    ? { fields: { email: refusal.message } as Record<string, string>, unmatched: false }
    : describeFieldErrors(refusal?.fieldErrors, labels);
  const fieldsNamed = Object.keys(refused).length > 0;
  const firstRefused = Object.keys(labels).find((field) => refused[field]);
  useEffect(() => {
    if (firstRefused) document.getElementById(firstRefused)?.focus();
  }, [error, firstRefused]);

  // An error that names no field, such as a refused sign-up, belongs to all.
  function fieldProps(field: string, helpId?: string) {
    const invalid = Boolean(fieldsNamed ? refused[field] : error);
    const errorId = fieldsNamed ? `${field}-error` : 'register-error';
    return {
      'aria-invalid': invalid || undefined,
      'aria-describedby': [invalid && errorId, helpId].filter(Boolean).join(' ') || undefined,
    };
  }
  function fieldMessage(field: string) {
    return refused[field] ? (
      <p id={`${field}-error`} className="text-sm text-destructive">{refused[field]}</p>
    ) : null;
  }

  return (
    <Card className="w-full max-w-sm">
      <CardHeader>
        <CardTitle level={2} className="text-xl">{t('createAccount')}</CardTitle>
        <CardDescription>
          {t('registerForAccount')}
        </CardDescription>
      </CardHeader>
      <CardContent>
        <form onSubmit={handleSubmit} className="flex flex-col gap-4">
          <div className="flex flex-col gap-1.5">
            <Label htmlFor="username" className="text-xs">{t('username')}</Label>
            <Input
              id="username"
              type="text"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              placeholder={t('chooseUsername')}
              required
              minLength={3}
              autoComplete="username"
              className="h-10"
              {...fieldProps('username')}
            />
            {fieldMessage('username')}
          </div>
          <div className="flex flex-col gap-1.5">
            <Label htmlFor="email" className="text-xs">{t('email')}</Label>
            <Input
              id="email"
              type="email"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              placeholder={t('enterEmail')}
              required
              autoComplete="email"
              className="h-10"
              {...fieldProps('email')}
            />
            {fieldMessage('email')}
          </div>
          <div className="flex flex-col gap-1.5">
            <Label htmlFor="password" className="text-xs">{t('password')}</Label>
            <PasswordInput
              id="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder={t('choosePassword')}
              required
              autoComplete="new-password"
              className="h-10"
              {...fieldProps('password', 'password-hint')}
            />
            {fieldMessage('password')}
            <p id="password-hint" className="text-xs text-muted-foreground">{t('passwordRequirement')}</p>
          </div>
          {error && (unmatched || !fieldsNamed) && (
            <p id="register-error" className="text-destructive text-sm" role="alert">{error.message}</p>
          )}
          <Button type="submit" disabled={loading || !username.trim() || !email.trim() || !password} className="h-[42px] w-full font-semibold">
            {loading && <Loader2 className="size-4 animate-spin" />}
            {loading ? t('creatingAccount') : t('createAccount')}
          </Button>
          <p className="text-center text-sm text-muted-foreground">
            {t('alreadyHaveAccount')}{' '}
            <Link to="/login" className="text-primary underline hover:text-primary/80">
              {t('signIn')}
            </Link>
          </p>
          {isSafeHttpUrl(privacyUrl) && (
            <p className="text-center text-xs text-muted-foreground">
              {t('registerConsentNote')}{' '}
              <a
                href={privacyUrl}
                target="_blank"
                rel="noopener noreferrer"
                className="underline hover:text-foreground"
              >
                {t('privacyPolicy')}
              </a>
              {t('consentNoteSuffix')}
            </p>
          )}
        </form>
      </CardContent>
    </Card>
  );
}
