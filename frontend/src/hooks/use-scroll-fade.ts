import { useEffect, useState } from 'react';

/**
 * Mask class for a horizontally scrolling strip. It fades only a side that has
 * content hidden past it, and is undefined while everything fits.
 *
 * `items` identifies the strip's contents: a new value observes the new children.
 */
export function useScrollFade(strip: HTMLElement | null, items?: unknown): string | undefined {
  const [fade, setFade] = useState({ start: false, end: false });
  useEffect(() => {
    if (!strip) return;
    const update = () => {
      const max = strip.scrollWidth - strip.clientWidth;
      const offset = Math.abs(strip.scrollLeft);
      const next = { start: offset > 1, end: max - offset > 1 };
      setFade((prev) => (prev.start === next.start && prev.end === next.end ? prev : next));
    };
    update();
    strip.addEventListener('scroll', update, { passive: true });
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(update);
    observer?.observe(strip);
    // The strip keeps its box when a tab grows, as when a font loads; the tabs report that.
    for (const el of strip.querySelectorAll(':scope > *, :scope > * > *')) observer?.observe(el);
    return () => {
      strip.removeEventListener('scroll', update);
      observer?.disconnect();
    };
  }, [strip, items]);

  if (!strip) return undefined;
  if (fade.start && fade.end) {
    return '[mask-image:linear-gradient(to_right,transparent,black_2rem,black_calc(100%-2rem),transparent)]';
  }
  if (fade.start) return '[mask-image:linear-gradient(to_right,transparent,black_2rem)]';
  if (fade.end) return '[mask-image:linear-gradient(to_right,black_calc(100%-2rem),transparent)]';
  return undefined;
}
