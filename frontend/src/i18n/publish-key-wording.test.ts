import { describe, expect, it } from 'vitest';
import de from './locales/de/admin.json';
import en from './locales/en/admin.json';
import es from './locales/es/admin.json';
import fr from './locales/fr/admin.json';
import zh from './locales/zh/admin.json';

const WORDING = [
  { locale: 'en', admin: en, updates: 'updates maps you published', denies: 'existing map' },
  { locale: 'es', admin: es, updates: 'actualiza los mapas que publicaste', denies: 'mapa existente' },
  { locale: 'fr', admin: fr, updates: 'met à jour les cartes que vous avez publiées', denies: 'carte existante' },
  { locale: 'de', admin: de, updates: 'aktualisiert Karten, die Sie', denies: 'bestehende Karte' },
  { locale: 'zh', admin: zh, updates: '更新您从桌面程序或通过清单发布的地图', denies: '已有地图' },
];

describe('publish key description', () => {
  it.each(WORDING)('says in $locale that the key updates maps it published', (entry) => {
    const text = entry.admin.apiKeys.scopePublishDescription;
    expect(text).toContain(entry.updates);
    expect(text).not.toContain(entry.denies);
  });
});
