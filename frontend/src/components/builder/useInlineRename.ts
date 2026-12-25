import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type ChangeEvent,
  type KeyboardEvent,
  type MouseEvent,
} from 'react';
import { useStackEscapeMode } from '@/components/builder/stack-escape-modes';

// StackRow and FolderGroupRow share this inline-rename state machine,
// including the subtle blur-double-fire / committingRef / Radix
// onCloseAutoFocus focus-race logic.

interface UseInlineRenameOptions {
  /** Current display value — used as the initial edit value and the Escape revert target. */
  value: string;
  /** Commit handler. Receives the trimmed name, or null when the field is empty. */
  onCommit: (next: string | null) => void;
  /** Hand focus back to the row (or rename trigger)
   *  after commit or Escape-cancel — unmounting the focused input otherwise
   *  drops focus to <body>. Deferred a frame and skipped when focus already
   *  landed somewhere real (e.g. a blur-commit caused by clicking another
   *  control must not steal that click's focus). */
  restoreFocus?: () => void;
}

export function useInlineRename({ value, onCommit, restoreFocus }: UseInlineRenameOptions) {
  const [editing, setEditing] = useState(false);
  const [nameValue, setNameValue] = useState('');
  const escapeRef = useRef(false);
  const committingRef = useRef(false);
  const inputRef = useRef<HTMLInputElement | null>(null);
  // Gates Radix DropdownMenu's `restoreFocus` (onCloseAutoFocus) so the rename
  // input keeps focus after the kebab menu closes; without it Radix steals
  // focus back to the trigger in real browsers (jsdom did not exercise the race).
  const skipCloseAutoFocusRef = useRef(false);

  // Focus + select the rename input once React commits it. rAF defers past the
  // commit; the onCloseAutoFocus gate prevents Radix from re-stealing focus.
  useEffect(() => {
    if (editing) {
      requestAnimationFrame(() => {
        if (inputRef.current) {
          inputRef.current.focus();
          inputRef.current.select();
        }
      });
    }
  }, [editing]);

  const startRename = useCallback(() => {
    // Escape unmounts the focused input, so no blur fires and commit() (the
    // only other place escapeRef clears) never runs. Without this reset the
    // first Enter of the NEXT rename would be swallowed as a stale escape.
    escapeRef.current = false;
    setNameValue(value);
    setEditing(true);
  }, [value]);

  // See restoreFocus in the options doc above.
  const restoreFocusAfterExit = useCallback(() => {
    if (!restoreFocus) return;
    requestAnimationFrame(() => {
      const active = document.activeElement;
      if (!active || active === document.body) restoreFocus();
    });
  }, [restoreFocus]);

  const commit = useCallback(() => {
    if (escapeRef.current) {
      escapeRef.current = false;
      return;
    }
    if (committingRef.current) return; // block blur double-fire after Enter
    committingRef.current = true;
    setEditing(false);
    onCommit(nameValue.trim() || null);
    restoreFocusAfterExit();
    // committingRef stays true during the synchronous blur triggered by
    // setEditing(false); reset it async so a later genuine focus+blur is allowed.
    requestAnimationFrame(() => {
      committingRef.current = false;
    });
  }, [nameValue, onCommit, restoreFocusAfterExit]);

  const cancel = useCallback(() => {
    escapeRef.current = true;
    setEditing(false);
    setNameValue(value);
    restoreFocusAfterExit();
  }, [value, restoreFocusAfterExit]);
  useStackEscapeMode(editing, cancel);

  const inputHandlers = {
    onChange: (e: ChangeEvent<HTMLInputElement>) => setNameValue(e.target.value),
    onBlur: commit,
    onKeyDown: (e: KeyboardEvent<HTMLInputElement>) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        commit();
      }
      if (e.key === 'Escape') cancel();
    },
    onClick: (e: MouseEvent<HTMLInputElement>) => e.stopPropagation(),
  };

  /** Pass to DropdownMenuContent's onCloseAutoFocus to keep focus on the input
   *  after the rename menu item closes the menu. */
  const handleMenuCloseAutoFocus = (e: Event) => {
    if (skipCloseAutoFocusRef.current) {
      e.preventDefault();
      skipCloseAutoFocusRef.current = false;
    }
  };

  return {
    editing,
    setEditing,
    nameValue,
    inputRef,
    inputHandlers,
    startRename,
    skipCloseAutoFocusRef,
    handleMenuCloseAutoFocus,
  };
}
