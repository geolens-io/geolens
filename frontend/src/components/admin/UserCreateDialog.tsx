import { useState, useEffect } from 'react';
import { useTranslation } from 'react-i18next';
import { Loader2 } from 'lucide-react';
import { useCreateUser } from '@/hooks/use-admin';
import { ApiError } from '@/api/client';
import { describeFieldErrors } from '@/lib/error-map';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { PasswordInput } from '@/components/ui/password-input';
import { Label } from '@/components/ui/label';
import { RoleSelect } from './RoleSelect';

interface UserCreateDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
}

export function UserCreateDialog({ open, onOpenChange }: UserCreateDialogProps) {
  const { t } = useTranslation(['admin', 'auth']);
  const [username, setUsername] = useState('');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [role, setRole] = useState('viewer');

  const createUser = useCreateUser();
  const fieldLabels = {
    username: t('userCreate.labels.username'),
    email: t('userCreate.labels.email'),
    password: t('userCreate.labels.password'),
  };
  const fieldErrors = describeFieldErrors(
    createUser.error instanceof ApiError ? createUser.error.fieldErrors : undefined,
    fieldLabels,
  );
  // Focus the first field the server refused, once its message is rendered,
  // so a screen reader reads the label and the message tied to it.
  const firstInvalidField = Object.keys(fieldLabels).find(
    (field) => fieldErrors.fields[field],
  );
  useEffect(() => {
    if (firstInvalidField) document.getElementById(`create-${firstInvalidField}`)?.focus();
  }, [createUser.error, firstInvalidField]);
  const showSummary =
    createUser.error && (fieldErrors.unmatched || Object.keys(fieldErrors.fields).length === 0);

  function fieldProps(field: string, helpId?: string) {
    const refused = Boolean(fieldErrors.fields[field]);
    return {
      'aria-invalid': refused || undefined,
      'aria-describedby': [refused && `create-${field}-error`, helpId].filter(Boolean).join(' ') || undefined,
    };
  }

  function fieldMessage(field: string) {
    const message = fieldErrors.fields[field];
    return message ? (
      <p id={`create-${field}-error`} className="text-sm text-destructive">
        {message}
      </p>
    ) : null;
  }

  const resetCreateUser = createUser.reset;
  useEffect(() => {
    if (open) {
      resetCreateUser();
      setUsername('');
      setEmail('');
      setPassword('');
      setRole('viewer');
    }
  }, [open, resetCreateUser]);

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    try {
      await createUser.mutateAsync({
        username,
        password,
        email: email || undefined,
        role,
      });
      onOpenChange(false);
    } catch {
      // error displayed inline
    }
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>{t('userCreate.title')}</DialogTitle>
          <DialogDescription>{t('userCreate.description')}</DialogDescription>
        </DialogHeader>
        <form onSubmit={handleSubmit} className="space-y-4">
          <div className="space-y-2">
            <Label htmlFor="create-username">{t('userCreate.labels.username')}</Label>
            <Input
              id="create-username"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              required
              minLength={3}
              placeholder={t('userCreate.placeholders.username')}
              {...fieldProps('username')}
            />
            {fieldMessage('username')}
          </div>
          <div className="space-y-2">
            <Label htmlFor="create-email">{t('userCreate.labels.email')}</Label>
            <Input
              id="create-email"
              type="email"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              required
              placeholder={t('userCreate.placeholders.email')}
              {...fieldProps('email')}
            />
            {fieldMessage('email')}
          </div>
          <div className="space-y-2">
            <Label htmlFor="create-password">{t('userCreate.labels.password')}</Label>
            <PasswordInput
              id="create-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              required
              autoComplete="new-password"
              {...fieldProps('password', 'create-password-hint')}
            />
            <p id="create-password-hint" className="text-xs text-muted-foreground">
              {t('auth:passwordRequirement')}
            </p>
            {fieldMessage('password')}
          </div>
          <div className="space-y-2">
            <Label htmlFor="create-role">{t('userCreate.labels.role')}</Label>
            <RoleSelect id="create-role" value={role} onChange={setRole} />
          </div>
          {showSummary && (
            <p className="text-sm text-destructive">
              {createUser.error instanceof Error ? createUser.error.message : t('userCreate.error')}
            </p>
          )}
          <DialogFooter>
            <Button variant="outline" type="button" onClick={() => onOpenChange(false)}>
              {t('common:cancel')}
            </Button>
            <Button type="submit" disabled={createUser.isPending}>
              {createUser.isPending && <Loader2 className="size-4 animate-spin" />}
              {createUser.isPending ? t('userCreate.creating') : t('common:create')}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
