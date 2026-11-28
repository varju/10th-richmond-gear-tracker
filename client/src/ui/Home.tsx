import { rows } from "../lib/inventory";
import { filterParams, withQuery } from "../lib/listUrl";
import { dueToPack, todayIso } from "../lib/reservations";
import { navigate, useRoute } from "../lib/router";
import type { Store } from "../lib/store";
import { useShell } from "../shell";
import { useStore } from "../useStore";
import { useFolds } from "./folds";
import { ItemList } from "./ItemList";
import { Page } from "./Page";
import { datesLabel } from "./Reservations";
import { Alerts } from "./Sections";
import { RouteLink } from "./RouteLink";

/**
 * Home at a locker: what someone came to do, and nothing else. Scan is the
 * usual next move, and its card picks check-out or return (FR-OUT-06); search
 * is the fallback for gear with no sticker (FR-OUT-02, FR-OUT-07), and a new
 * item is the labelling walk.
 * Everything else lives behind the menu.
 */
export function Home({ store }: { store: Store }) {
  useStore(store);
  const route = useRoute();
  const { now } = useShell();
  const query = route.query.get("q") ?? "";

  // Replace, not push: typing a search must not fill the back button with keystrokes.
  const show = (text: string) => navigate(withQuery("/", filterParams(text, {})), true);

  const list = query ? rows(store.state, { query }) : [];
  // The list unmounts when the search clears; this sees it end, so the next search starts with its folds open.
  useFolds(query ? { query, filter: {} } : undefined);
  const packing = dueToPack(store.state, todayIso(now()));

  return (
    <Page
      title="Gear Tracker"
      actions={
        <>
          <RouteLink className="primary tall" to="/scan">
            Scan
          </RouteLink>
          {packing.length > 0 && (
            <section aria-label="Ready to pack">
              <ul className="items">
                {packing.map((r) => (
                  <li key={r.id}>
                    <RouteLink className="item" to={`/scan?reservation=${r.id}`}>
                      <span className="item-name">{r.event}</span>
                      <span className="muted small">{datesLabel(r)}</span>
                    </RouteLink>
                  </li>
                ))}
              </ul>
            </section>
          )}
          <RouteLink className="" to="/items/new">
            New item
          </RouteLink>
        </>
      }
    >
      {/* First, so the keyboard pushing everything up never carries it off screen. */}
      <label className="tight search">
        <span>Search</span>
        <input type="search" value={query} onChange={(e) => show(e.target.value)} autoComplete="off" />
      </label>
      <Alerts store={store} />
      {query ? (
        list.length === 0 ? (
          <p>Nothing matches.</p>
        ) : (
          <ItemList store={store} list={list} look={{ query, filter: {} }} />
        )
      ) : (
        <p className="muted">
          Scan a code to check gear out, return it, or look it up. Search by name for gear with no sticker.
        </p>
      )}
    </Page>
  );
}
