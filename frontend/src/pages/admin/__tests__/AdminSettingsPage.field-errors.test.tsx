import { act, render, screen, waitFor } from '@/test/test-utils';
import { useMutation, type UseMutationResult } from '@tanstack/react-query';
import { ApiError } from '@/api/client';
import { AdminSettingsPage } from '@/pages/admin/AdminSettingsPage';

const hoisted = vi.hoisted(() => ({
  tab: 'ai',
  update: null as UseMutationResult<unknown, Error, Record<string, unknown>> | null,
}));

vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>();
  return { ...actual, apiFetch: vi.fn(() => new Promise(() => {})) };
});

vi.mock('@/components/admin/settings/EnvOnlyBanner', () => ({ EnvOnlyBanner: () => null }));
vi.mock('@/components/admin/settings/SettingsGeneralTab', () => ({
  SettingsGeneralTab: () => <div data-testid="settings-general-tab" />,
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
      data: { env_only: false, tabs: { ai: [], general: [] } },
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
  it('drops a refused save once the admin leaves the tab and comes back', async () => {
    hoisted.tab = 'ai';
    const { rerender } = render(<AdminSettingsPage />);

    await act(async () => {
      await hoisted.update!.mutateAsync({ llm_model: 'x' }).catch(() => undefined);
    });
    await waitFor(() =>
      expect(screen.getByLabelText('Model')).toHaveAttribute('aria-invalid', 'true'),
    );

    hoisted.tab = 'general';
    rerender(<AdminSettingsPage />);
    expect(await screen.findByTestId('settings-general-tab')).toBeInTheDocument();

    hoisted.tab = 'ai';
    rerender(<AdminSettingsPage />);
    expect(screen.getByLabelText('Model')).not.toHaveAttribute('aria-invalid');
  });
});
