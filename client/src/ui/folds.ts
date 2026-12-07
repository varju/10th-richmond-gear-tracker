import { useEffect, useState } from "react";
import type { Filter } from "../lib/inventory";
import { entryState, setEntryState } from "../lib/router";

/** What a narrowed list shows. */
export interface Look {
  query: string;
  filter: Filter;
}

/** Whether one look refines the other: the same filter, and one query starts the other. */
export function refines(a: Look, b: Look): boolean {
  if (JSON.stringify(a.filter) !== JSON.stringify(b.filter)) return false;
  const x = a.query.trim().toLowerCase();
  const y = b.query.trim().toLowerCase();
  return x.startsWith(y) || y.startsWith(x);
}

/** The look that started the run, and which run of refining searches it belongs to. */
type Seen = { look?: string; run: number };
type Fold = boolean | { open: boolean; look: string };
type Stored = { all?: Record<string, boolean>; narrowed?: { run: number; folds: Record<string, Fold> } };

/**
 * Folds opened or shut by hand, kept with the history entry so Back brings them back.
 * One set while browsing; while narrowed, one set per run, each fold shown while the search refines the one it was set in.
 */
export function useFolds(look?: Look) {
  const [, refold] = useState(0);
  const id = look === undefined ? undefined : JSON.stringify(look);
  const seen = entryState("foldRun") as Seen | undefined;
  const last = seen?.look === undefined ? undefined : (JSON.parse(seen.look) as Look);
  const base = seen?.run ?? 0;
  const run = look === undefined || (last !== undefined && refines(last, look)) ? base : base + 1;
  useEffect(() => {
    // Written only when a run starts or ends, not per keystroke: each write is a history replaceState.
    if ((seen?.run ?? 0) !== run || (seen?.look === undefined) !== (id === undefined)) {
      setEntryState("foldRun", { look: id, run } satisfies Seen);
    }
  }, [id, run, seen]);

  const stored = (key: string) => (entryState(key) ?? {}) as Stored;
  const held = (s: Stored) => (s.narrowed?.run === run ? s.narrowed.folds : {});
  const current = (s: Stored, at: Look) =>
    Object.fromEntries(
      Object.entries(held(s)).flatMap(([i, f]): [string, boolean][] =>
        typeof f === "boolean" ? [[i, f]] : refines(JSON.parse(f.look) as Look, at) ? [[i, f.open]] : [],
      ),
    );
  const folds = (key: string): Record<string, boolean> =>
    look === undefined ? stored(key).all ?? {} : current(stored(key), look);
  const setFolds = (key: string, ids: string[], value: boolean) => {
    const s = stored(key);
    const set = Object.fromEntries(ids.map((i) => [i, value]));
    setEntryState(
      key,
      look === undefined
        ? { ...s, all: { ...s.all, ...set } }
        : {
            ...s,
            narrowed: {
              run,
              folds: { ...held(s), ...Object.fromEntries(ids.map((i) => [i, { open: value, look: id! }])) },
            },
          },
    );
    refold((n) => n + 1);
  };
  return { folds, setFolds };
}
