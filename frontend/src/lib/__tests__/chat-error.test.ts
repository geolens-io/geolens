import { ApiError } from '@/api/client';
import { chatErrorKey } from '../chat-error';

it('reads a 401 as an expired session only when the refresh was refused', () => {
  const refused = new ApiError('unauthorized', 401);
  const unconfirmed = Object.assign(new ApiError('unauthorized', 401), { unconfirmed: true });
  expect(chatErrorKey(refused)).toBe('common:viewer.ai.errorSessionExpired');
  expect(chatErrorKey(unconfirmed)).toBeNull();
});
