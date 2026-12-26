import { API_BASE } from '@/lib/constants';

export const GEOLENS_SPRITE_ID = 'geolens';

/**
 * The address of the icon sprite. A new `version` makes an open page ask again.
 * It is never left out: at the bare address a browser can still hold a picture
 * that an earlier release let it keep for an hour.
 */
export function mapSpriteUrl(extension: '' | '.png' = '', version = 1): string {
  return `${API_BASE}/maps/sprites/${GEOLENS_SPRITE_ID}${extension}?v=${version}`;
}
