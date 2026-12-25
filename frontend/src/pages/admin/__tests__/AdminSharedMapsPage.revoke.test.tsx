import { screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { vi } from 'vitest';
import { render } from '@/test/test-utils';
import { AdminSharedMapsPage } from '../AdminSharedMapsPage';

const embed = (id: string) => ({
  id,
  token_hint: id,
  is_active: true,
  expires_at: null,
  use_count: 0,
  last_used_at: null,
  allowed_origins: null,
});

vi.mock('@/hooks/use-admin', () => ({
  useShareTokens: () => ({
    data: {
      tokens: [
        { id: 's1', map_id: 'm1', map_name: 'Parcels', token: 't', is_active: true, expires_at: null, created_at: '2026-01-01T00:00:00Z', created_by: 'a', embed_token_count: 2 },
      ],
      total: 1,
    },
    isLoading: false,
    isError: false,
  }),
  useAdminRevokeShareToken: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useAdminEmbedTokens: () => ({ data: { tokens: [embed('e1'), embed('e2')] }, isLoading: false, isError: false }),
  useBulkRevokeEmbedTokens: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));

it('asks about one embed token in the singular and two in the plural', async () => {
  const user = userEvent.setup();
  render(<AdminSharedMapsPage />);
  await user.click(screen.getByRole('button', { name: 'Embeds — Parcels' }));
  const [first, second] = ['e1', 'e2'].map((id) => screen.getByRole('checkbox', { name: new RegExp(id) }));

  await user.click(first);
  await user.click(screen.getByRole('button', { name: /revoke selected/i }));
  const question = await screen.findByRole('alertdialog');
  expect(question).toHaveTextContent('Revoke 1 embed token?');
  await user.click(within(question).getByRole('button', { name: 'Cancel' }));

  await user.click(second);
  await user.click(screen.getByRole('button', { name: /revoke selected/i }));
  expect(await screen.findByRole('alertdialog')).toHaveTextContent('Revoke 2 embed tokens?');
});
