// French and Spanish put "de" between a million and the thing counted
// ("1000000 de cartes"), so every "many" form does the same.
const files = import.meta.glob<Record<string, unknown>>('./locales/{es,fr}/*.json', {
  eager: true,
  import: 'default',
});

function leaves(node: unknown, key: string): Array<[string, string]> {
  if (typeof node === 'string') return [[key, node]];
  return Object.entries(node as Record<string, unknown>).flatMap(([k, v]) => leaves(v, `${key}.${k}`));
}

// A count followed by a word other than "de", or by a connective that leaves
// nothing to count ("{{count}} sur {{total}}", "Mostrar {{count}} más").
const BARE_COUNT = /\{\{(?:count|value|formattedCount|total)(?:, number)?\}\} (?!de |d[’']|sur |de\{|más$|más[.,])\p{L}/u;

it('puts "de" after a count in every Spanish and French "many" form', () => {
  const bare = Object.entries(files)
    .flatMap(([file, content]) => leaves(content, file))
    .filter(([key, value]) => key.endsWith('_many') && BARE_COUNT.test(value));
  expect(bare).toEqual([]);
});
