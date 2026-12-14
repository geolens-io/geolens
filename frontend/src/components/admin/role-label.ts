import type { Translator } from '@/i18n/translator';

export function roleLabel(t: Translator, role: string) {
  return role === 'viewer' || role === 'editor' || role === 'admin'
    ? t(`roles.${role}`)
    : role;
}
