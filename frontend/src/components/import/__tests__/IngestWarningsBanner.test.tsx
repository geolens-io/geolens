import { render, screen } from '@/test/test-utils';
import i18next from 'i18next';
import { I18nextProvider } from 'react-i18next';
import deImport from '@/i18n/locales/de/import.json';
import userEvent from '@testing-library/user-event';
import { IngestWarningsBanner } from '../IngestWarningsBanner';
import type { IngestJobWarning } from '@/types/api';

function job(warnings: IngestJobWarning[]) {
  return {
    warnings,
    archive_failed: false,
    temporal_parse_errors: {},
  };
}

describe('IngestWarningsBanner', () => {
  it('starts compact on dataset visits while retaining severe warning details', async () => {
    const user = userEvent.setup();
    render(<IngestWarningsBanner compact job={job([{
      kind: 'mercator_clip',
      details: { dropped_features: 12, clipped_features: 3, clip_skipped: false, polar_only: false },
    }])} />);

    const toggle = screen.getByRole('button', { name: /Some data may have changed/ });
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    expect(screen.getByText('12 features lost their geometry entirely')).not.toBeVisible();
    await user.click(toggle);
    expect(toggle).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByText('12 features lost their geometry entirely')).toBeVisible();
  });

  it('counts a table collision once alongside a separate data warning', async () => {
    const user = userEvent.setup();
    const message = "Table name 'sample' already exists, using 'sample_2'";
    render(<IngestWarningsBanner compact job={{
      ...job([{ kind: 'zm_dropped', details: { features: 4 } }]),
      warning_message: message,
    }} />);

    await user.click(screen.getByRole('button', { name: /2 data warnings/ }));
    expect(screen.getByText(message)).toBeVisible();
    expect(screen.getByText('4 features lost their Z or M values')).toBeVisible();
  });

  it.each([
    ['already exists', 'existiert bereits'],
    ['is reserved', 'ist reserviert'],
  ])('translates a table name that %s without counting it twice', async (reason, translated) => {
    const user = userEvent.setup();
    const i18n = i18next.createInstance();
    await i18n.init({ lng: 'de', resources: { de: { import: deImport } }, ns: ['import'] });
    render(
      <I18nextProvider i18n={i18n}>
        <IngestWarningsBanner compact job={{
          ...job([{ kind: 'zm_dropped', details: { features: 4 } }]),
          warning_message: `Table name 'orte' ${reason}, using 'orte_2'`,
        }} />
      </I18nextProvider>,
    );

    await user.click(screen.getByRole('button', { name: /2 Datenwarnungen/ }));
    expect(screen.getByText(`Der Tabellenname „orte“ ${translated}. GeoLens verwendet „orte_2“.`)).toBeVisible();
    expect(screen.getByText(/4 Objekte/)).toBeVisible();
  });

  it('keeps unfamiliar warning messages visible', () => {
    const message = "Table name 'sample' has been shortened";
    render(<IngestWarningsBanner job={{ ...job([]), warning_message: message }} />);
    expect(screen.getByText(message)).toBeVisible();
  });

  it('keeps an archive failure explicit in the compact summary', () => {
    render(<IngestWarningsBanner compact job={{ ...job([]), archive_failed: true }} />);
    expect(screen.getByRole('button', { name: /Original file unavailable/ })).toBeInTheDocument();
  });

  it('counts the features that lost Z or M and summarizes it as data loss', async () => {
    const user = userEvent.setup();
    render(<IngestWarningsBanner compact job={job([{
      kind: 'zm_dropped',
      details: { features: 4 },
    }])} />);

    await user.click(screen.getByRole('button', { name: /Some data may have changed/ }));
    expect(screen.getByText('Z or M values not kept')).toBeVisible();
    expect(screen.getByText('4 features lost their Z or M values')).toBeVisible();
  });

  it('leaves out the warnings a publish manifest reports to its client', () => {
    const { container } = render(
      <IngestWarningsBanner
        job={{
          ...job([]),
          warnings: [
            { kind: 'manifest_attribute_unmatched', details: { source_names: ['A'] } },
            {
              kind: 'manifest_collection_refused',
              details: { collection_id: 'c', reason: 'refused' },
            },
          ],
        }}
      />,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it('renders nothing when the job has no warnings', () => {
    const { container } = render(<IngestWarningsBanner job={job([])} />);
    expect(container).toBeEmptyDOMElement();
  });

  // The Mercator clamp destroys geometry, so it must not be silent.
  it('names the dropped feature count for a mercator_clip warning', () => {
    render(
      <IngestWarningsBanner
        job={job([
          {
            kind: 'mercator_clip',
            details: { dropped_features: 12, clipped_features: 3, clip_skipped: false, polar_only: false },
          },
        ])}
      />,
    );

    expect(
      screen.getByText('Geometry outside the Web Mercator bounds'),
    ).toBeInTheDocument();
    expect(
      screen.getByText('12 features lost their geometry entirely'),
    ).toBeInTheDocument();
    expect(
      screen.getByText('3 features were trimmed at the boundary'),
    ).toBeInTheDocument();
    // The envelope bounds BOTH axes, so the copy must not
    // blame latitude — a point at lon 400 / lat 0 is dropped by the X bound.
    expect(
      screen.getByText(/longitude -180° to 180° and latitude/),
    ).toBeInTheDocument();
  });

  it('does not blame the source when the clip only trimmed the poles', () => {
    render(
      <IngestWarningsBanner
        job={job([
          {
            kind: 'mercator_clip',
            details: { dropped_features: 1, clipped_features: 2, clip_skipped: false, polar_only: true },
          },
        ])}
      />,
    );

    expect(screen.getByText(/Features near the poles were trimmed/)).toBeInTheDocument();
    expect(screen.queryByText(/Check both the coordinate order/)).not.toBeInTheDocument();
  });

  it('uses the singular form for a single dropped feature', () => {
    render(
      <IngestWarningsBanner
        job={job([
          {
            kind: 'mercator_clip',
            details: { dropped_features: 1, clipped_features: 0, clip_skipped: false, polar_only: false },
          },
        ])}
      />,
    );

    expect(
      screen.getByText('1 feature lost its geometry entirely'),
    ).toBeInTheDocument();
    // A zero clipped count must not render an empty bullet.
    expect(screen.queryByText(/was trimmed/)).not.toBeInTheDocument();
  });

  // A skipped clip (narrow-validity CRS) lost nothing but must
  // not be silent — and must not claim geometry was clipped away.
  it('explains a skipped clip instead of claiming geometry was removed', () => {
    render(
      <IngestWarningsBanner
        job={job([
          {
            kind: 'mercator_clip',
            details: {
              dropped_features: 0,
              clipped_features: 0,
              clip_skipped: true,
              polar_only: false,
            },
          },
        ])}
      />,
    );

    expect(
      screen.getByText('Geometry outside the Web Mercator bounds'),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/boundary check was skipped/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/clipped away during import/)).not.toBeInTheDocument();
    expect(screen.queryByText(/lost/)).not.toBeInTheDocument();
  });

  it('names the empty layers and unread files an import left out', () => {
    render(
      <IngestWarningsBanner
        job={{
          ...job([]),
          source_parts_skipped: {
            empty_layers: ['Outer'],
            ignored_files: ['a.kml', 'b.kml'],
            attributes_at_risk: true,
          },
        }}
      />,
    );

    expect(screen.getByText('Layers without features: Outer')).toBeInTheDocument();
    expect(screen.getByText('KML files that were not read: a.kml, b.kml')).toBeInTheDocument();
    expect(screen.getAllByText(/may be missing/)).toHaveLength(1);
  });

  it('still renders the pre-existing warning kinds', () => {
    render(
      <IngestWarningsBanner
        job={job([
          { kind: 'reserved_rename', details: [{ original: 'geom', renamed: 'src_geom' }] },
          {
            kind: 'dbf_truncation_collision',
            details: [{ truncated: 'population', originals: ['population_2020', 'population_2021'] }],
          },
        ])}
      />,
    );

    expect(
      screen.getByText('Reserved column names renamed'),
    ).toBeInTheDocument();
    expect(
      screen.getByText('Shapefile field name collisions'),
    ).toBeInTheDocument();
  });
});
