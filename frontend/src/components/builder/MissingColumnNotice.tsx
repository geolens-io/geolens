import { useTranslation } from 'react-i18next';

interface MissingColumnNoticeProps {
  /** The column a style, label or filter reads. */
  column: string | null | undefined;
  columns: { name: string }[];
  /** What to do about it in this tab. */
  help: string;
}

// Every tile carries gid, though the column list leaves it out.
export function isMissingColumn(column: string | null | undefined, columns: { name: string }[]) {
  return Boolean(column) && column !== 'gid' && !columns.some((c) => c.name === column);
}

/** Says that a setting reads a column the dataset no longer has. */
export function MissingColumnNotice({ column, columns, help }: MissingColumnNoticeProps) {
  const { t } = useTranslation('builder');
  if (!isMissingColumn(column, columns)) return null;
  return (
    <p className="rounded-md bg-warning/15 px-2 py-1.5 text-mini leading-snug text-warning">
      {t('missingColumn', { column })} {help}
    </p>
  );
}
