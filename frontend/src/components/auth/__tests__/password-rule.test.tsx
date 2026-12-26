/** Every form that takes a new password states the rule, and a refusal names what is missing. */
import type { ReactElement } from 'react';
import userEvent from '@testing-library/user-event';
import { render, screen, waitFor } from '@/test/test-utils';
import { ApiError } from '@/api/client';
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
vi.mock('@/hooks/use-settings', () => ({ useBranding: () => ({ data: undefined }) }));
const person = { id: 'u1', username: 'sample', roles: ['viewer'], must_change_password: true } as UserResponse;
vi.mock('@/hooks/use-auth', () => ({ useAuth: () => ({ user: person, login: vi.fn(), logout: vi.fn() }) }));

const tooFewClasses = (field: string) => [
  { loc: ['body', field], type: 'password_too_few_classes', ctx: { min_classes: 3 } },
];
function refusal(field: string): ApiError {
  const error = new ApiError('The submitted values are invalid.', 422);
  error.fieldErrors = tooFewClasses(field);
  return error;
}
/** Answers the form's own request as the server does; only the network is replaced. */
function answer(status: number, body: object | string) {
  const fetchMock = vi.fn(async () => new Response(typeof body === 'string' ? body : JSON.stringify(body), { status }));
  vi.stubGlobal('fetch', fetchMock);
  return fetchMock;
}
const refusedPassword = (field: string) => ({
  type: 'about:blank',
  title: 'Validation Error',
  status: 422,
  detail: `body.${field}: Password must include at least 3 of: lowercase, uppercase, digit, symbol`,
  errors: tooFewClasses(field),
});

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
afterEach(() => {
  useAuthStore.setState({ token: null });
  vi.unstubAllGlobals();
});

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

async function register() {
  const user = userEvent.setup();
  render(<RegisterForm onSuccess={vi.fn()} />);
  await user.type(screen.getByLabelText('Username'), 'sample');
  await user.type(screen.getByLabelText('Email'), 'sample@example.com');
  const password = screen.getByLabelText('Password', { selector: 'input' });
  await user.type(password, 'lowercaseletters');
  await user.click(screen.getByRole('button', { name: 'Create Account' }));
  return password;
}

it('register marks only the refused password', async () => {
  const fetchMock = answer(422, refusedPassword('password'));
  const password = await register();

  await waitFor(() => expect(password).toHaveAccessibleDescription(expect.stringMatching(MISSING)));
  expect(password).toHaveFocus();
  expect(password).toHaveAttribute('aria-invalid', 'true');
  expect(screen.getByLabelText('Username')).not.toHaveAttribute('aria-invalid');
  expect(screen.getByLabelText('Email')).not.toHaveAttribute('aria-invalid');
  expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  expect(fetchMock).toHaveBeenCalledTimes(1);
});

it('register marks the email whose domain the server does not accept', async () => {
  answer(403, { detail: 'Email domain is not permitted' });
  await register();

  const email = screen.getByLabelText('Email');
  await waitFor(() => expect(email).toHaveAccessibleDescription(
    'This server accepts only certain email domains. Use another address or ask an administrator.',
  ));
  expect(email).toHaveFocus();
  expect(email).toHaveAttribute('aria-invalid', 'true');
  expect(screen.getByLabelText('Username')).not.toHaveAttribute('aria-invalid');
  expect(screen.queryByRole('alert')).not.toBeInTheDocument();
});

it.each([
  ['a refusal that names no field', 403, { detail: 'Registration is disabled' }, 'Registration is disabled'],
  ['an answer without JSON', 502, '<html></html>', 'The service is temporarily unavailable. Try again later.'],
])('register explains %s', async (_name, status, body, message) => {
  answer(status, body);
  await register();
  expect(await screen.findByRole('alert')).toHaveTextContent(message);
});

it('change password marks only the refused new password', async () => {
  answer(422, refusedPassword('new_password'));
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
