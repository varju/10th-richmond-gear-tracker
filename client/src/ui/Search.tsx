import type { ReactNode } from "react";
import { countItems, type Filter, isLooking, isNarrowing, items, rows } from "../lib/inventory";
import { filterParams, readFilter, withQuery } from "../lib/listUrl";
import { navigate, useRoute } from "../lib/router";
import type { Store } from "../lib/store";
import { useShell } from "../shell";
import { useStore } from "../useStore";
import { Filters } from "./Filters";
import { type Look, useFolds } from "./folds";
import { ItemList } from "./ItemList";
import { plural, syncLabel } from "./labels";

interface Props {
  store: Store;
  /** The screen's path; the search and filters are kept in its query string. */
  path: "/" | "/items";
  /** Shown in place of the results while nothing is typed or filtered. Without it the whole list shows. */
  idle?: ReactNode;
}

/** The phone's search: box, count, filters and list (FR-INV-07, FR-INV-25, FR-INV-85). */
export function Search({ store, path, idle }: Props) {
  useStore(store);
  const route = useRoute();
  const query = route.query.get("q") ?? "";
  const filter = readFilter(route.query);
  const typed = query.trim() !== "";
  const look = isLooking(query.trim(), filter) ? { query, filter } : undefined;

  // Replace, not push: typing a search must not fill the back button with keystrokes.
  const show = (text: string, next: Filter) => navigate(withQuery(path, filterParams(text, next)), true);
  const showing = idle === undefined || typed || isNarrowing(filter);

  return (
    <>
      {/* First, so the keyboard pushing everything up never carries it off screen. */}
      <label className="tight search">
        <span>Search</span>
        <input type="search" value={query} onChange={(e) => show(e.target.value, filter)} autoComplete="off" />
      </label>
      {showing ? (
        <Results store={store} query={query} filter={filter} look={look} onFilter={(f) => show(query, f)} />
      ) : (
        <>
          {filter.retired && <Filters store={store} filter={filter} onChange={(f) => show(query, f)} />}
          {idle}
        </>
      )}
      {idle !== undefined && <HomeFolds look={look} />}
    </>
  );
}

/** The list unmounts when Home goes idle; this sees the search end, so the next one starts with its folds open. */
function HomeFolds({ look }: { look: Look | undefined }) {
  useFolds(look);
  return null;
}

interface ResultsProps {
  store: Store;
  query: string;
  filter: Filter;
  look: Look | undefined;
  onFilter: (filter: Filter) => void;
}

function Results({ store, query, filter, look, onFilter }: ResultsProps) {
  const state = store.state;
  const { now } = useShell();
  const list = rows(state, { ...filter, query });
  const empty = items(state).length === 0;

  return (
    <>
      <p className="muted small">
        {plural(countItems(list), "item")}
        {store.meta.last_sync_at !== undefined && ` · ${syncLabel(store.meta.last_sync_at, now(), false, null)}`}
      </p>
      {empty ? (
        <p>Nothing here yet. Scan a code or add a new item.</p>
      ) : (
        <>
          <Filters store={store} filter={filter} onChange={onFilter} />
          <ItemList store={store} list={list} showUnits={Boolean(filter.needs)} look={look} />
        </>
      )}
    </>
  );
}
