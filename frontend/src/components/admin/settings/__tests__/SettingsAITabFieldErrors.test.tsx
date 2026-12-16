import { render, screen } from '@/test/test-utils';
import { ApiError } from '@/api/client';
import type { SettingItem } from '@/api/settings';
import { SettingsAITab } from '../SettingsAITab';

vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>();
  return { ...actual, apiFetch: vi.fn() };
});

vi.mock('@/hooks/use-permissions', () => ({
  usePermissions: () => ({ can: () => false }),
}));

vi.mock('@/hooks/use-settings', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/use-settings')>();
  return { ...actual, useApiKeyStatus: () => ({ data: undefined }) };
});

const settings: SettingItem[] = [
  { key: 'llm_provider', value: 'openai_compatible', source: 'default', label: 'LLM Provider' },
];

function refusal(errors: unknown[]): ApiError {
  const error = new ApiError('The submitted values are invalid.', 422);
  error.fieldErrors = errors;
  return error;
}

describe('SettingsAITab field errors', () => {
  it('marks the input a refused save names and focuses it', () => {
    render(
      <SettingsAITab
        settings={settings}
        envOnly={false}
        onSave={vi.fn()}
        onReset={vi.fn()}
        isSaving={false}
        saveFailed
        saveError={refusal([
          { loc: ['body', 'settings', 'openai_base_url'], type: 'value_error', ctx: {} },
        ])}
      />,
    );

    const input = screen.getByLabelText('OpenAI-Compatible Base URL');
    expect(input).toHaveAttribute('aria-invalid', 'true');
    expect(input).toHaveAccessibleDescription(
      'OpenAI-Compatible Base URL has an invalid value.',
    );
    expect(input).toHaveFocus();
    expect(screen.getByLabelText('Model')).not.toHaveAttribute('aria-invalid');
  });

  it('marks nothing without a refused save', () => {
    render(
      <SettingsAITab settings={settings} envOnly={false} onSave={vi.fn()} onReset={vi.fn()} isSaving={false} />,
    );
    expect(document.querySelector('[aria-invalid]')).toBeNull();
  });
});
