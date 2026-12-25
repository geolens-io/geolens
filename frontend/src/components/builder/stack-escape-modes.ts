import { createContext, useContext, useEffect, useEffectEvent, type RefObject } from 'react';

type EndMode = () => void;

/**
 * The active modes of a stack shown in a sheet, latest last. Null where the
 * stack is a page column: Escape then reaches the row handlers by itself.
 */
export const StackEscapeModesContext = createContext<RefObject<EndMode[]> | null>(null);

/**
 * Registers a mode Escape should end before it closes the sheet around the
 * stack. The sheet's dialog hears Escape on the document in the capture phase,
 * before any row handler, and focus may sit outside the row that owns the mode,
 * so the sheet ends the latest mode itself.
 */
export function useStackEscapeMode(active: boolean, onEnd: EndMode) {
  const modes = useContext(StackEscapeModesContext);
  const end = useEffectEvent(onEnd);
  useEffect(() => {
    if (!active || !modes) return;
    const list = modes.current;
    const entry = () => end();
    list.push(entry);
    return () => {
      list.splice(list.indexOf(entry), 1);
    };
  }, [active, modes]);
}
