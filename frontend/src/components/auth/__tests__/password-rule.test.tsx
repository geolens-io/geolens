/** Every form that takes a new password states the rule, and a refusal names what is missing. */
import type { ReactElement } from 'react';
import userEvent from '@testing-library/user-event';
import { render, screen, waitFor } from '@/test/test-utils';
import { ApiError } from '@/api/client';
import { changePassword, registerUser } from '@/api/auth';
import { UserCreateDialog } from '@/components/admin/UserCreateDialog';
import { UserResetPasswordDialog } from '@/components/admin/UserResetPasswordDialog';
import { ChangePasswordPage } from '@/pages/ChangePasswordPage';
import { useAuthStore } from '@/stores/auth-store';
import type { UserResponse } from '@/types/api';
import { RegisterForm } from '../RegisterForm';

const admin = vi.hoisted(() => ({
  mutation: { mutateAsync: vi.fn(), reset: vi.fn(), error: null as unknown, isPending: false },
}));
vi.mock('@/hooks/use-admin', () => ({
  useCreateUser: () => admin.mutation,
  useResetUserPassword: () => admin.mutation,
}));
vi.mock('@/api/auth', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/api/auth')>(),
  registerUser: vi.fn(),
  changePassword: vi.fn(),
}));
vi.mock('@/hooks/use-settings', () => ({ useBranding: () => ({ data: undefined }) }));
const person = { id: 'u1', username: 'sample', roles: ['viewer'], must_change_password: true } as UserResponse;
vi.mock('@/hooks/use-auth', () => ({ useAuth: () => ({ user: person, login: vi.fn(), logout: vi.fn() }) }));

function refusal(field: string): ApiError {
  const error = new ApiError('The submitted values are invalid.', 422);
  error.fieldErrors = [
    { loc: ['body', field], type: 'password_too_few_classes', ctx: { min_classes: 3 } },
  ];
  return error;
}

const RULE = 'Use a long password that mixes lowercase letters, uppercase letters, digits and symbols.';
const MISSING = /must include at least 3 of these: lowercase letters, uppercase letters, digits, symbols/;

const forms: [string, string, ReactElement][] = [
  ['register', 'Password', <RegisterForm onSuccess={vi.fn()} />],
  ['change password', 'New password', <ChangePasswordPage />],
  ['create user', 'Password', <UserCreateDialog open onOpenChange={vi.fn()} />],
  ['reset password', 'New password', <UserResetPasswordDialog user={person} open onOpenChange={vi.fn()} />],
];

beforeEach(() => {
  admin.mutation.error = null;
  useAuthStore.setState({ token: 'token' });
});
afterEach(() => useAuthStore.setState({ token: null }));

it.each(forms)('%s describes a good password and leaves the exact rule to the server', (_name, label, form) => {
  render(form);
  const input = screen.getByLabelText(label, { selector: 'input' });
  expect(input).toHaveAccessibleDescription(RULE);
  expect(input).not.toHaveAttribute('minlength');
});

it.each(forms.slice(2))('%s says what a refused password misses', (_name, label, form) => {
  admin.mutation.error = refusal('password');
  render(form);
  const input = screen.getByLabelText(label, { selector: 'input' });
  expect(input).toHaveAccessibleDescription(expect.stringMatching(MISSING));
  expect(input).toHaveAttribute('aria-invalid', 'true');
});

it('register marks only the refused password', async () => {
  vi.mocked(registerUser).mockRejectedValue(refusal('password'));
  const user = userEvent.setup();
  render(<RegisterForm onSuccess={vi.fn()} />);
  await user.type(screen.getByLabelText('Username'), 'sample');
  await user.type(screen.getByLabelText('Email'), 'sample@example.com');
  const password = screen.getByLabelText('Password', { selector: 'input' });
  await user.type(password, 'lowercaseletters');
  await user.click(screen.getByRole('button', { name: 'Create Account' }));

  await waitFor(() => expect(password).toHaveAccessibleDescription(expect.stringMatching(MISSING)));
  expect(password).toHaveFocus();
  expect(screen.getByLabelText('Username')).not.toHaveAttribute('aria-invalid');
  expect(screen.queryByText('The submitted values are invalid.')).not.toBeInTheDocument();
});

it('change password marks only the refused new password', async () => {
  vi.mocked(changePassword).mockRejectedValue(refusal('new_password'));
  const user = userEvent.setup();
  render(<ChangePasswordPage />);
  await user.type(screen.getByLabelText('Current password'), 'placeholder');
  const next = screen.getByLabelText('New password');
  await user.type(next, 'lowercaseletters');
  await user.type(screen.getByLabelText('Confirm new password'), 'lowercaseletters');
  await user.click(screen.getByRole('button', { name: 'Change password' }));

  await waitFor(() => expect(next).toHaveAccessibleDescription(expect.stringMatching(MISSING)));
  expect(next).toHaveFocus();
  expect(screen.getByLabelText('Current password')).not.toHaveAttribute('aria-invalid');
});
