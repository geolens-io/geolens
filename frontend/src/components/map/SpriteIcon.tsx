import { useMapSprite } from '@/hooks/use-maps';
import { mapSpriteUrl } from '@/lib/map-sprite';
import { cn } from '@/lib/utils';
import type { LegendSwatch } from './legend-facts';

/**
 * A map icon cut from the sprite sheet the map draws from, so it looks as it does
 * on the map, and readers without an account can load it. An icon the sheet lacks
 * leaves its space empty, as the map does. On a dark panel it sits on a light
 * chip, since a dark icon would disappear there.
 */
export function SpriteIcon({ icon, opacity = 1, size = 18, className }: {
  icon: NonNullable<LegendSwatch['icon']>;
  opacity?: number;
  size?: number;
  className?: string;
}) {
  const { data: sprite } = useMapSprite();
  const name = icon.id.replace(/^geolens:/, '');
  const cell = sprite && Object.hasOwn(sprite, name) ? sprite[name] : null;
  let sheet: React.CSSProperties = {};
  if (sprite && cell) {
    const cells = Object.values(sprite);
    const scale = size / Math.max(cell.width, cell.height);
    const sheetWidth = Math.max(...cells.map(({ x, width }) => x + width));
    const sheetHeight = Math.max(...cells.map(({ y, height }) => y + height));
    sheet = {
      backgroundImage: `url("${mapSpriteUrl('.png', cells.length)}")`,
      backgroundPosition: `${-cell.x * scale}px ${-cell.y * scale}px`,
      backgroundSize: `${sheetWidth * scale}px ${sheetHeight * scale}px`,
    };
  }
  return (
    <span
      data-testid="sprite-icon"
      data-icon={name}
      aria-hidden="true"
      className={cn('inline-flex shrink-0 rounded-sm forced-color-adjust-none dark:not-forced-colors:bg-[var(--legend-backing,#f2f3f0)]', className)}
    >
      <span
        className="bg-no-repeat"
        style={{
          width: size,
          height: size,
          ...sheet,
          ...(icon.rotate ? { transform: `rotate(${icon.rotate}deg)` } : {}),
          ...(opacity < 1 ? { opacity } : {}),
        }}
      />
    </span>
  );
}
