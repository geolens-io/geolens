import { useEffect, useRef, type ReactNode } from 'react';

interface PluginCalloutProps {
  /** Id of the map tool that opened the panel: the callout's name, and where focus returns. */
  openerId: string;
  /** Distance from the callout's top to the opener's middle, where the caret points; null hides it. */
  caretTop: number | null;
  children: ReactNode;
}

/**
 * An open plugin attached to the map tool that opened it: a caret toward the
 * tool and no header, since the pressed tool is its title and its toggle. It
 * is non-modal, so the map stays usable while it is open. When it closes on
 * Escape, or while focus is inside it, focus returns to the tool.
 */
export function PluginCallout({ openerId, caretTop, children }: PluginCalloutProps) {
  const focusInside = useRef(false);

  useEffect(() => {
    // The plugin's own Escape handler closes it on the same key press.
    let escaped = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return;
      escaped = true;
      clearTimeout(timer);
      timer = setTimeout(() => { escaped = false; });
    };
    window.addEventListener('keydown', onKeyDown, true);
    return () => {
      window.removeEventListener('keydown', onKeyDown, true);
      clearTimeout(timer);
      if (escaped || focusInside.current) document.getElementById(openerId)?.focus();
    };
  }, [openerId]);

  return (
    <div
      role="group"
      aria-labelledby={openerId}
      onFocus={() => { focusInside.current = true; }}
      onBlur={(e) => {
        // A focused node that unmounts with the callout blurs to nothing; that still counts as inside.
        if (e.relatedTarget && !e.currentTarget.contains(e.relatedTarget)) focusInside.current = false;
      }}
      className="relative flex min-h-0 min-w-48 flex-col rounded-lg border bg-background shadow-lg"
    >
      {caretTop !== null && (
        <span
          aria-hidden="true"
          className="absolute -left-[6.5px] size-3 rotate-45 border-b border-l bg-background"
          style={{ top: caretTop - 6 }}
        />
      )}
      <div className="min-h-0 overflow-auto max-h-80 p-2.5">{children}</div>
    </div>
  );
}
