import i18next from 'i18next';
import { formatRelativeTime } from '@/lib/relative-time';
import en from './locales/en/search.json';
import es from './locales/es/search.json';
import fr from './locales/fr/search.json';
import de from './locales/de/search.json';

const resources = { en, es, fr, de };

describe('search card.updatedFallback', () => {
  it.each(['en', 'es', 'fr', 'de'] as const)('does not repeat the time preposition in %s', async (lng) => {
    const i18n = i18next.createInstance();
    await i18n.init({
      lng,
      resources: { [lng]: { search: resources[lng] } },
      ns: ['search'],
      defaultNS: 'search',
    });
    const now = new Date('2026-03-01T12:00:00Z');
    const relative = formatRelativeTime(new Date('2026-03-01T11:50:00Z'), now, lng);
    const text = i18n.t('card.updatedFallback', { time: relative });

    // Intl already supplies "hace", "il y a" or "vor".
    const prepositions = text.split(' ').filter((w) => ['hace', 'il', 'vor'].includes(w.toLowerCase()));
    expect(prepositions).toHaveLength(lng === 'en' ? 0 : 1);
    expect(text).toContain(relative);
  });
});
