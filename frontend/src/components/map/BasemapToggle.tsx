import { useState, useRef, useEffect, type FocusEvent as ReactFocusEvent, type KeyboardEvent as ReactKeyboardEvent } from 'react';
import { Check, Layers } from 'lucide-react';
import { useBasemaps } from '@/hooks/use-settings';
import { basemapThumbnail } from '@/lib/basemap-utils';
import { cn } from '@/lib/utils';

interface BasemapToggleProps {
  value: string;
  onChange: (id: string) => void;
  title?: string;
  className?: string;
}

const POPOVER_ID = 'basemap-toggle-popover';

/** Basemap selector — keyboard-complete disclosure (aria-expanded/controls,
 *  aria-current on options, Escape-to-close, focus-return to trigger). */
export function BasemapToggle({ value, onChange, title = 'Change basemap', className }: BasemapToggleProps) {
  const { data: basemaps } = useBasemaps();
  const [open, setOpen] = useState(false);
  const containerRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);

  const enabled = (basemaps ?? []).filter((b) => b.enabled);

  // Shared close-and-return-focus helper
  function closeAndReturnFocus() {
    setOpen(false);
    triggerRef.current?.focus();
  }

  // Close on outside click
  useEffect(() => {
    if (!open) return;
    function handleMouseDown(e: MouseEvent) {
      if (containerRef.current && !containerRef.current.contains(e.target as Node)) {
        closeAndReturnFocus();
      }
    }
    document.addEventListener('mousedown', handleMouseDown);
    return () => document.removeEventListener('mousedown', handleMouseDown);
  }, [open]);

  // The picker is a disclosure that is open only while focus is inside it, so the
  // focused control owns Escape; consuming it here keeps FeaturePopup's document
  // fallback from also closing.
  function handleKeyDown(e: ReactKeyboardEvent<HTMLDivElement>) {
    if (e.key !== 'Escape' || !open) return;
    e.preventDefault();
    e.stopPropagation();
    closeAndReturnFocus();
  }

  function handleBlur(e: ReactFocusEvent<HTMLDivElement>) {
    if (open && !e.currentTarget.contains(e.relatedTarget)) setOpen(false);
  }

  if (enabled.length <= 1) return null;

  return (
    // The menu can't rise above this element's own layer, so while open it goes over the basemap notice and the legend.
    // eslint-disable-next-line jsx-a11y/no-static-element-interactions -- Escape and focus-out from any control inside close the picker
    <div ref={containerRef} onKeyDown={handleKeyDown} onBlur={handleBlur} className={cn('relative', className, open && 'z-40')}>
      {/* Trigger: shows current basemap thumbnail */}
      <button
        ref={triggerRef}
        type="button"
        onClick={() => setOpen(!open)}
        className="relative block rounded-lg border-2 border-foreground/70 ring-1 ring-background shadow-lg overflow-hidden hover:border-primary/50 transition-[color,background-color,box-shadow,border-color,opacity] duration-200 ease-out focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        title={title}
        aria-label={title}
        aria-expanded={open}
        aria-controls={open ? POPOVER_ID : undefined}
      >
        {/* The button's aria-label already names the control,
            so the thumbnail is decorative (was double-announced). Also dropped
            aria-haspopup="menu": the popover is a role="group" disclosure, not a
            menu, and aria-expanded already conveys the disclosure. */}
        <img
          src={basemapThumbnail(value)}
          alt=""
          className="size-11 sm:size-16 object-cover"
        />
        <span
          aria-hidden="true"
          className="absolute bottom-0.5 end-0.5 flex size-5 items-center justify-center rounded-sm bg-background text-foreground shadow-sm"
        >
          <Layers className="size-3.5" />
        </span>
      </button>

      {/* Popover: list of basemap options with labels */}
      {open && (
        // eslint-disable-next-line jsx-a11y/no-noninteractive-element-interactions -- keeps a click on padding from blurring focus out of the picker
        <div
          id={POPOVER_ID}
          role="group"
          aria-label={title}
          onMouseDown={(e) => { if (!(e.target as HTMLElement).closest('button')) e.preventDefault(); }}
          className="absolute bottom-0 left-full ms-2 bg-background/95 backdrop-blur-sm border rounded-lg shadow-lg p-2 flex flex-col gap-1.5 min-w-[140px]"
        >
          {enabled.map((b) => {
            const isActive = value === b.id;
            return (
              <button
                key={b.id}
                type="button"
                aria-current={isActive ? true : undefined}
                onClick={() => { onChange(b.id); closeAndReturnFocus(); }}
                className={cn(
                  'flex items-center gap-2 rounded-md px-1.5 py-1 transition-[color,background-color,box-shadow,border-color,opacity] duration-200 ease-out text-start focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
                  isActive
                    ? 'bg-accent'
                    : 'hover:bg-accent/50',
                )}
                aria-label={b.label}
              >
                {/* Decorative; the visible label text and the
                    button aria-label already name this option. */}
                <img
                  src={basemapThumbnail(b.id)}
                  alt=""
                  className="w-9 h-9 rounded-sm border object-cover shrink-0"
                />
                <span className="text-xs font-medium truncate flex-1">{b.label}</span>
                {isActive && <Check className="h-3.5 w-3.5 text-primary shrink-0" aria-hidden="true" />}
              </button>
            );
          })}
        </div>
      )}
    </div>
  );
}
