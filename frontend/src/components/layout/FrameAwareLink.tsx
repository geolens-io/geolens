import type { ComponentProps } from 'react';
import { Link } from 'react-router';
import { useTranslation } from 'react-i18next';

/**
 * A link into the app that opens in a new tab when `outsideFrame` is set, so a
 * framed page sends the reader to GeoLens instead of loading it inside the
 * host page. Button asChild merges its class and data attributes into this
 * element, so they pass through.
 */
export function FrameAwareLink({
  to,
  outsideFrame,
  children,
  ...props
}: Omit<ComponentProps<'a'>, 'href'> & { to: string; outsideFrame: boolean }) {
  const { t } = useTranslation('common');
  if (!outsideFrame) {
    return (
      <Link to={to} {...props}>
        {children}
      </Link>
    );
  }
  return (
    <a href={to} target="_blank" rel="noopener noreferrer" {...props}>
      {children}
      <span className="sr-only"> {t('viewer.opensInNewTab')}</span>
    </a>
  );
}
