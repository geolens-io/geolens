import { render, screen } from '@/test/test-utils';
import { ApiError } from '@/api/client';
import { UserCreateDialog } from '../UserCreateDialog';

const { createUser } = vi.hoisted(() => ({
  createUser: { mutateAsync: vi.fn(), reset: vi.fn(), error: null as unknown, isPending: false },
}));

vi.mock('@/hooks/use-admin', () => ({
  useCreateUser: () => createUser,
}));

function refusal(errors: unknown[]): ApiError {
  const error = new ApiError('The submitted values are invalid.', 422);
  error.fieldErrors = errors;
  return error;
}

describe('UserCreateDialog field errors', () => {
  it('marks each refused field and drops the summary when every error matched', () => {
    createUser.error = refusal([
      { loc: ['body', 'username'], type: 'string_too_short', ctx: { min_length: 3 } },
      { loc: ['body', 'password'], type: 'value_error', ctx: {} },
    ]);
    render(<UserCreateDialog open onOpenChange={vi.fn()} />);

    const username = screen.getByLabelText('Username');
    expect(username).toHaveAttribute('aria-invalid', 'true');
    expect(username).toHaveAccessibleDescription('Username must contain at least 3 characters.');
    expect(username).toHaveFocus();
    expect(screen.getByLabelText('Password')).toHaveAccessibleDescription(
      expect.stringMatching(/^Password has an invalid value\./),
    );
    expect(screen.getByLabelText('Email')).not.toHaveAttribute('aria-invalid');
    expect(screen.queryByText('The submitted values are invalid.')).not.toBeInTheDocument();
  });

  it('keeps the summary for an error no field matches', () => {
    createUser.error = refusal([
      { loc: ['body', 'username'], type: 'missing', ctx: {} },
      { loc: ['body'], type: 'extra_forbidden', ctx: {} },
    ]);
    render(<UserCreateDialog open onOpenChange={vi.fn()} />);

    expect(screen.getByLabelText('Username')).toHaveAttribute('aria-invalid', 'true');
    expect(screen.getByText('The submitted values are invalid.')).toBeInTheDocument();
  });

  it('shows only the summary for an error with no field list', () => {
    createUser.error = new ApiError('Username already exists', 409);
    render(<UserCreateDialog open onOpenChange={vi.fn()} />);

    expect(screen.getByText('Username already exists')).toBeInTheDocument();
    expect(document.querySelector('[aria-invalid]')).toBeNull();
  });
});
