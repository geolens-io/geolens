import type { ReactNode } from 'react';

/** Top-centred column over the map that never grows past the map's height. */
export function DrawingOverlay({ children }: { children: ReactNode }) {
  return (
    <div className="pointer-events-none absolute inset-0 z-10 [container-type:size]">
      <div className="pointer-events-auto absolute top-3 left-1/2 flex max-h-[calc(100cqh-1.5rem)] -translate-x-1/2 flex-col items-center gap-2">
        {children}
      </div>
    </div>
  );
}
