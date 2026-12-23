import userEvent from '@testing-library/user-event';
import { act, render, screen, waitFor } from '@/test/test-utils';
import { useMutation, type UseMutationResult } from '@tanstack/react-query';
import { ApiError } from '@/api/client';
import { AdminSettingsPage } from '@/pages/admin/AdminSettingsPage';

const hoisted = vi.hoisted(() => ({
  tab: 'ai',
  update: null as UseMutationResult<unknown, Error, Record<string, unknown>> | null,
  release: null as (() => void) | null,
}));

vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>();
  return { ...actual, apiFetch: vi.fn(() => new Promise(() => {})) };
});

vi.mock('@/components/admin/settings/EnvOnlyBanner', () => ({ EnvOnlyBanner: () => null }));
vi.mock('@/components/admin/settings/SettingsGeneralTab', () => ({
  SettingsGeneralTab: ({
    onSave,
    isSaving,
    saveFailed,
  }: {
    onSave: (changes: Record<string, unknown>) => void;
    isSaving: boolean;
    saveFailed?: boolean;
  }) => (
    <div data-testid="settings-general-tab">
      <button onClick={() => onSave({ a: 1 })}>send save</button>
      <span>{`general saving=${isSaving} failed=${Boolean(saveFailed)}`}</span>
    </div>
  ),
}));
vi.mock('@/components/admin/settings/SettingsAuthTab', () => ({
  SettingsAuthTab: ({ isSaving }: { isSaving: boolean }) => (
    <span>{`auth saving=${isSaving}`}</span>
  ),
}));
vi.mock('@/hooks/use-document-title', () => ({ useDocumentTitle: vi.fn() }));
vi.mock('@/hooks/use-unsaved-guard', () => ({
  useUnsavedGuard: () => ({ state: 'unblocked', proceed: vi.fn(), reset: vi.fn() }),
}));
vi.mock('@/hooks/use-edition', () => ({ useEdition: () => ({ isEnterprise: false }) }));
vi.mock('@/hooks/use-permissions', () => ({ usePermissions: () => ({ can: () => false }) }));

vi.mock('@/hooks/use-settings', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/use-settings')>();
  function useRefusingUpdate() {
    const mutation = useMutation<unknown, Error, Record<string, unknown>>({
      mutationFn: async () => {
        await new Promise<void>((resolve) => {
          hoisted.release = resolve;
        });
        const error = new ApiError('The submitted values are invalid.', 422);
        error.fieldErrors = [
          { loc: ['body', 'settings', 'llm_model'], type: 'value_error', ctx: {} },
        ];
        throw error;
      },
    });
    hoisted.update = mutation;
    return mutation;
  }
  return {
    ...actual,
    useAllSettings: () => ({
      data: { env_only: false, tabs: { ai: [{ key: 'llm_model', value: 'm', source: 'default', label: 'Model' }], general: [] } },
      isLoading: false,
      isError: false,
    }),
    useConfigMode: () => ({ data: { env_only: false } }),
    useUpdateSettings: useRefusingUpdate,
    useResetSettings: () => ({ mutateAsync: vi.fn(), isPending: false }),
    useApiKeyStatus: () => ({ data: undefined }),
  };
});

vi.mock('react-router', async () => {
  const actual = await vi.importActual<typeof import('react-router')>('react-router');
  return { ...actual, useParams: () => ({ tab: hoisted.tab }) };
});

describe('AdminSettingsPage field errors', () => {
  it('shows a refused save only on the tab that sent it', async () => {
    hoisted.tab = 'general';
    const { rerender } = render(<AdminSettingsPage />);

    await act(async () => {
      screen.getByRole('button', { name: 'send save' }).click();
    });
    await act(async () => {
      hoisted.release!();
    });
    await waitFor(() => expect(screen.getByText('general saving=false failed=true')).toBeInTheDocument());

    hoisted.tab = 'ai';
    rerender(<AdminSettingsPage />);
    expect(screen.getByLabelText('Model')).not.toHaveAttribute('aria-invalid');

    hoisted.tab = 'general';
    rerender(<AdminSettingsPage />);
    expect(screen.getByText('general saving=false failed=true')).toBeInTheDocument();
  });

  it('keeps Save disabled on another tab while a save is in flight', async () => {
    hoisted.tab = 'general';
    const { rerender } = render(<AdminSettingsPage />);

    await act(async () => {
      screen.getByRole('button', { name: 'send save' }).click();
    });
    expect(screen.getByText('general saving=true failed=false')).toBeInTheDocument();

    hoisted.tab = 'auth';
    rerender(<AdminSettingsPage />);
    // test-wait: the query cache batches observer notifications onto a timer
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 10));
    });
    expect(screen.getByText('auth saving=true')).toBeInTheDocument();

    await act(async () => {
      hoisted.release!();
    });
  });

  it('keeps a discarded refusal retired after leaving the tab and coming back', async () => {
    const user = userEvent.setup();
    hoisted.tab = 'ai';
    const { rerender } = render(<AdminSettingsPage />);

    await user.type(screen.getByLabelText('Model'), 'x');
    await user.click(screen.getByRole('button', { name: 'Save' }));
    await act(async () => {
      hoisted.release!();
    });
    await waitFor(() =>
      expect(screen.getByLabelText('Model')).toHaveAttribute('aria-invalid', 'true'),
    );
    await user.click(screen.getByRole('button', { name: /discard/i }));
    expect(screen.getByLabelText('Model')).not.toHaveAttribute('aria-invalid');

    hoisted.tab = 'general';
    rerender(<AdminSettingsPage />);
    hoisted.tab = 'ai';
    rerender(<AdminSettingsPage />);
    expect(screen.getByLabelText('Model')).not.toHaveAttribute('aria-invalid');
  });
});
