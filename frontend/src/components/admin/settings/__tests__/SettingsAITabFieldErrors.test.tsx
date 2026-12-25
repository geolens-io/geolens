import userEvent from '@testing-library/user-event';
import { act, render, screen, waitFor } from '@/test/test-utils';
import { ApiError } from '@/api/client';
import type { SettingItem } from '@/api/settings';
import { useState, type ComponentProps } from 'react';
import { SettingsAITab as Tab } from '../SettingsAITab';

function SettingsAITab(props: ComponentProps<typeof Tab>) {
  const [keys, setKeys] = useState<readonly string[]>([]);
  return (
    <Tab
      {...props}
      dismissedFieldKeys={keys}
      onDismissFieldErrors={(more) => setKeys((prev) => [...prev, ...more])}
    />
  );
}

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

  const refusedUrl = () =>
    refusal([{ loc: ['body', 'settings', 'openai_base_url'], type: 'value_error', ctx: {} }]);

  it('retires the refusal when the draft is discarded', async () => {
    const user = userEvent.setup();
    render(
      <SettingsAITab
        settings={[
          ...settings,
          { key: 'openai_base_url', value: 'https://a.test', source: 'overridden', label: 'URL' },
        ]}
        envOnly={false}
        onSave={vi.fn()}
        onReset={vi.fn()}
        isSaving={false}
        saveFailed
        saveError={refusedUrl()}
      />,
    );
    const input = screen.getByLabelText('OpenAI-Compatible Base URL');
    await user.type(input, 'x');
    await user.click(screen.getByRole('button', { name: /discard/i }));
    expect(input).not.toHaveAttribute('aria-invalid');
  });

  it('retires the refusal when the field is reset', async () => {
    const user = userEvent.setup();
    const onReset = vi.fn().mockResolvedValue(true);
    render(
      <SettingsAITab
        settings={[
          ...settings,
          { key: 'openai_base_url', value: 'https://a.test', source: 'overridden', label: 'URL' },
        ]}
        envOnly={false}
        onSave={vi.fn()}
        onReset={onReset}
        isSaving={false}
        saveFailed
        saveError={refusedUrl()}
      />,
    );
    const input = screen.getByLabelText('OpenAI-Compatible Base URL');
    expect(input).toHaveAttribute('aria-invalid', 'true');
    await user.click(screen.getByRole('button', { name: /reset/i }));
    await waitFor(() => expect(input).not.toHaveAttribute('aria-invalid'));
  });

  it('keeps the refused field on screen after the provider changes', () => {
    render(
      <SettingsAITab
        settings={[{ key: 'llm_provider', value: 'anthropic', source: 'default', label: 'LLM Provider' }]}
        envOnly={false}
        onSave={vi.fn()}
        onReset={vi.fn()}
        isSaving={false}
        saveFailed
        saveError={refusedUrl()}
      />,
    );
    expect(screen.getByLabelText('OpenAI-Compatible Base URL')).toHaveFocus();
  });

  it.each([
    ['edited', 'x'],
    ['edited and changed back', 'x{Backspace}'],
  ])('keeps the refusal when the field was %s after the reset was sent', async (_name, keys) => {
    const user = userEvent.setup();
    let finish!: (ok: boolean) => void;
    const onReset = vi.fn(() => new Promise<boolean>((resolve) => { finish = resolve; }));
    render(
      <SettingsAITab
        settings={[
          ...settings,
          { key: 'openai_base_url', value: 'https://a.test', source: 'overridden', label: 'URL' },
        ]}
        envOnly={false}
        onSave={vi.fn()}
        onReset={onReset}
        isSaving={false}
        saveFailed
        saveError={refusedUrl()}
      />,
    );
    const input = screen.getByLabelText('OpenAI-Compatible Base URL');
    await user.click(screen.getByRole('button', { name: /reset/i }));
    await user.type(input, keys);
    await act(async () => finish(true));
    expect(onReset).toHaveBeenCalled();
    expect(input).toHaveAttribute('aria-invalid', 'true');
  });
});
