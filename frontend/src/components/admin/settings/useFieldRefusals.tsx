import { useEffect, useRef } from 'react';
import { ApiError } from '@/api/client';
import { describeFieldErrors } from '@/lib/error-map';

export interface FieldRefusalProps {
  /** The failed save's error, whose field errors mark the inputs they name. */
  saveError?: unknown;
  /** Fields whose refusal a discard or reset retired. The page holds them so
   *  they stay retired when the tab remounts. */
  dismissedFieldKeys?: readonly string[];
  onDismissFieldErrors?: (keys: readonly string[]) => void;
}

/** Marks the settings a refused save names, and focuses the first of them.
 *  `fields` lists each setting's input id and visible label in page order. */
export function useFieldRefusals<K extends string>(
  fields: Record<K, { id: string; label: string }>,
  { saveError, dismissedFieldKeys = [], onDismissFieldErrors }: FieldRefusalProps,
  form: {
    values: Record<string, unknown>;
    discard: () => void;
    onReset: (key: string) => Promise<boolean | void>;
  },
) {
  const keys = Object.keys(fields) as K[];
  const { fields: messages } = describeFieldErrors(
    saveError instanceof ApiError ? saveError.fieldErrors : undefined,
    Object.fromEntries(keys.map((key) => [`settings.${key}`, fields[key].label])),
  );
  const fieldError = (key: K) =>
    dismissedFieldKeys.includes(key) ? undefined : messages[`settings.${key}`];
  /** `helpId` names a description the input keeps with or without a refusal. */
  const invalidProps = (key: K, helpId?: string) => {
    const refused = Boolean(fieldError(key));
    const describedBy = [refused && `${fields[key].id}-refusal`, helpId].filter(Boolean).join(' ');
    return {
      ...(refused ? { 'aria-invalid': true } : {}),
      ...(describedBy ? { 'aria-describedby': describedBy } : {}),
    };
  };
  const invalidMessage = (key: K) =>
    fieldError(key) ? (
      <p id={`${fields[key].id}-refusal`} className="text-sm text-destructive">
        {fieldError(key)}
      </p>
    ) : null;

  // After a refused save, focus the first field the server named so a screen
  // reader reads its label and the message tied to it.
  const firstInvalid = keys.find(fieldError);
  const firstInvalidId = firstInvalid && fields[firstInvalid].id;
  useEffect(() => {
    if (firstInvalidId) document.getElementById(firstInvalidId)?.focus();
  }, [saveError, firstInvalidId]);

  const discard = () => {
    form.discard();
    onDismissFieldErrors?.(keys);
  };
  const valuesRef = useRef(form.values);
  valuesRef.current = form.values;
  const onReset = async (key: string) => {
    const sent = form.values[key];
    const succeeded = await form.onReset(key);
    // A field edited after the reset was sent holds a draft the server never
    // saw, so its refusal stands.
    if (succeeded === true && valuesRef.current[key] === sent) onDismissFieldErrors?.([key]);
    return succeeded;
  };

  return { fieldError, invalidProps, invalidMessage, discard, onReset };
}
