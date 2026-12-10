import en from './locales/en/builder.json';
import es from './locales/es/builder.json';
import fr from './locales/fr/builder.json';
import de from './locales/de/builder.json';
import zh from './locales/zh/builder.json';

// The editor button's visible text must be part of its accessible name (WCAG 2.5.3).
describe('layer editor attribute table button labels', () => {
  it.each([['en', en], ['es', es], ['fr', fr], ['de', de], ['zh', zh]])(
    'the %s visible label is contained in the accessible name',
    (_locale, bundle) => {
      const { attributeTableShort, openAttributeTable } = bundle.layerEditor;
      expect(openAttributeTable.toLowerCase()).toContain(attributeTableShort.toLowerCase());
    },
  );
});
