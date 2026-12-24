import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';

/** A code sample that a keyboard user can focus and scroll when a line overflows. */
export function SnippetPre({ client, children }: { client: string; children: ReactNode }) {
  const { t } = useTranslation('dataset');
  return (
    <pre
      role="region"
      aria-label={t('distributions.snippetLabel', { client })}
      tabIndex={0} // eslint-disable-line jsx-a11y/no-noninteractive-tabindex -- scrollable region must be keyboard-focusable when it overflows
      className="m-0 overflow-x-auto whitespace-pre-wrap px-5 py-4 font-mono text-xs leading-7 outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
    >
      {children}
    </pre>
  );
}
