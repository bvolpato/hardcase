import { useCallback, useLayoutEffect, useRef } from 'react';
import { useSearchParams } from 'react-router';

type Changes = Record<string, string | string[] | null>;

/**
 * View filters live in the URL, so a filtered page can be linked and survives reloads.
 * Empty values are removed; updates replace the history entry instead of adding one per keystroke.
 */
export function useUrlState() {
  const [params, setParams] = useSearchParams();
  const pending = useRef(params);
  useLayoutEffect(() => {
    pending.current = params;
  }, [params]);
  const update = useCallback(
    (changes: Changes) => {
      // Router setters do not queue functional updates like React state. Compose rapid
      // edits against the pending URL so a filter click cannot restore a cleared search.
      const next = new URLSearchParams(pending.current);
      for (const [key, value] of Object.entries(changes)) {
        next.delete(key);
        if (Array.isArray(value)) value.forEach((item) => next.append(key, item));
        else if (value) next.set(key, value);
      }
      pending.current = next;
      setParams(next, { replace: true });
    },
    [setParams],
  );
  return [params, update] as const;
}
