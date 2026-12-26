import type { ComponentProps, MouseEvent } from 'react';
import { Link, useNavigate } from 'react-router';

/**
 * A link to the sign-in page that comes back to the page it was pressed on.
 * The address is read on the press because the catalog's filters and a
 * dataset's open tab are written to it without the router.
 */
export function SignInLink({ onClick, ...props }: Omit<ComponentProps<typeof Link>, 'to' | 'state'>) {
  const navigate = useNavigate();
  function handleClick(event: MouseEvent<HTMLAnchorElement>) {
    onClick?.(event);
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    const { pathname, search, hash } = window.location;
    void navigate('/login', { state: { from: pathname + search + hash } });
  }
  return <Link {...props} to="/login" onClick={handleClick} />;
}
