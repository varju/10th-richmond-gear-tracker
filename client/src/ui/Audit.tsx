import { Fragment, useCallback, useEffect, useRef, useState } from "react";
import { type Api, ApiError, type AuditFilter, type ServerEvent, Offline } from "../lib/api";
import { details, entries, EVENT_TYPES } from "../lib/audit";
import { nameOf } from "../lib/inventory";
import type { State } from "../lib/replay";
import type { Store } from "../lib/store";
import { localMinute } from "../lib/time";
import { useStore } from "../useStore";
import { userName } from "./labels";
import { Page } from "./Page";
import { RouteLink } from "./RouteLink";

interface Props {
  store: Store;
  api: Api;
  /** Opened from an item's page (FR-USR-09). */
  item?: string | null;
}

function describe(e: unknown): string {
  if (e instanceof Offline) return "Needs a connection. The whole log lives on the server, not on this device.";
  if (e instanceof ApiError) return e.message;
  console.error(e);
  return "Something went wrong. Change a filter or reopen this screen to try again.";
}

/**
 * Each row once. A page is asked for by offset, so an event that lands between two pages
 * pushes the log down and the next page starts with the row the last one ended on.
 */
function unique(events: ServerEvent[]): ServerEvent[] {
  const seen = new Set<string>();
  return events.filter((e) => !seen.has(e.id) && Boolean(seen.add(e.id)));
}

/** Those with an entry in the log, deactivated included (FR-USR-06, FR-USR-36). */
function people(state: State, actors: string[]): { id: string; name: string }[] {
  return actors.map((id) => ({ id, name: userName(state, id) || id })).sort((a, b) => a.name.localeCompare(b.name));
}

function Row({ state, event, item, summary }: { state: State; event: ServerEvent; item?: string; summary: string }) {
  const [open, setOpen] = useState(false);
  return (
    <li>
      <details onToggle={(e) => setOpen(e.currentTarget.open)}>
        <summary>{summary}</summary>
        {open && (
          <dl className="facts">
            {item && (
              <>
                <dt>Item</dt>
                <dd>
                  <RouteLink to={`/items/${item}`}>{nameOf(state, item)}</RouteLink>
                </dd>
              </>
            )}
            {details(state, event, Boolean(item)).map((d, i) => (
              <Fragment key={i}>
                <dt>{d.label}</dt>
                <dd>{d.value}</dd>
              </Fragment>
            ))}
          </dl>
        )}
      </details>
    </li>
  );
}

/**
 * The whole log on one screen, for an Admin (FR-USR-24): what changed, who did
 * it, and when, narrowed by event, person, and a range of days.
 *
 * A device keeps 90 days (NFR-DATA-03), so this is always the server's answer
 * and needs a connection. It comes a page at a time, newest first.
 */
export function Audit({ store, api, item }: Props) {
  useStore(store);
  const [filter, setFilter] = useState<AuditFilter>(item ? { item } : {});
  const [events, setEvents] = useState<ServerEvent[] | null>(null);
  const [more, setMore] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [actors, setActors] = useState<string[]>([]);
  // Changing two filters quickly starts two reads. Only the last one asked for may answer.
  const asked = useRef(0);
  const failed = useRef<number | null>(null);

  const load = useCallback(
    async (from: AuditFilter, offset: number) => {
      const mine = ++asked.current;
      setBusy(true);
      setError(null);
      failed.current = null;
      try {
        const page = (await api.audit({ ...from, offset: offset || undefined })).data;
        if (asked.current !== mine) return;
        setEvents((held) => (offset === 0 ? page.events : [...(held ?? []), ...page.events]));
        setMore(page.more);
        // A server from before FR-USR-36 sends none: offer everyone known.
        if (offset === 0) setActors(page.actors ?? Object.keys(store.state.user ?? {}));
      } catch (e) {
        if (asked.current === mine) {
          if (e instanceof Offline || (e instanceof ApiError && e.status >= 500)) failed.current = offset;
          if (offset === 0) {
            setEvents(null);
            setMore(false);
          }
          setError(describe(e));
        }
      } finally {
        if (asked.current === mine) setBusy(false);
      }
    },
    [api, store],
  );

  const admin = store.admin;
  const back = item ? `/items/${encodeURIComponent(item)}` : "/settings";
  useEffect(() => {
    if (admin) void load(filter, 0);
  }, [admin, filter, load]);

  const filterNow = useRef(filter);
  useEffect(() => {
    filterNow.current = filter;
  });
  const retry = useCallback(() => {
    if (failed.current !== null) void load(filterNow.current, failed.current);
  }, [load]);
  useEffect(() => {
    if (!error) return;
    window.addEventListener("online", retry);
    return () => window.removeEventListener("online", retry);
  }, [error, retry]);
  // A successful sync proves the server answers, which `online` does not.
  const synced = store.meta.last_sync_at;
  const seenSync = useRef(synced);
  useEffect(() => {
    if (seenSync.current === synced) return;
    seenSync.current = synced;
    retry();
  }, [synced, retry]);

  if (!admin) {
    return (
      <Page title="Not found" back={back}>
        <p>Admins only.</p>
      </Page>
    );
  }

  const set = (patch: AuditFilter) => setFilter({ ...filter, ...patch });
  const shown = unique(events ?? []);
  const rows = entries(store.state, shown);

  return (
    <Page title="Audit log" back={back}>
      {filter.item && (
        <div className="row">
          <span>Item: {nameOf(store.state, filter.item)}</span>
          <RouteLink to="/settings/audit">Show every item</RouteLink>
        </div>
      )}
      <div className="row">
        <label className="tight">
          <span>What happened</span>
          <select value={filter.type ?? ""} onChange={(e) => set({ type: e.target.value || undefined })}>
            <option value="">Any</option>
            {EVENT_TYPES.map((t) => (
              <option key={t.value} value={t.value}>
                {t.label}
              </option>
            ))}
          </select>
        </label>
        <label className="tight">
          <span>Person</span>
          <select value={filter.actor ?? ""} onChange={(e) => set({ actor: e.target.value || undefined })}>
            <option value="">Anyone</option>
            {people(store.state, actors).map((p) => (
              <option key={p.id} value={p.id}>
                {p.name}
              </option>
            ))}
          </select>
        </label>
      </div>
      <div className="row">
        <label className="tight">
          <span>From</span>
          <input type="date" value={filter.from ?? ""} onChange={(e) => set({ from: e.target.value || undefined })} />
        </label>
        <label className="tight">
          <span>To</span>
          <input type="date" value={filter.to ?? ""} onChange={(e) => set({ to: e.target.value || undefined })} />
        </label>
      </div>

      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
      {!error && events !== null && rows.length === 0 && <p className="muted">Nothing matches.</p>}
      {rows.length > 0 && (
        <ol className="history" aria-label="Audit log">
          {rows.map((r) => (
            <Row
              key={r.id}
              state={store.state}
              event={r.event}
              item={r.item}
              summary={[r.what, r.on, userName(store.state, r.actor_id) || r.actor_id, localMinute(r.at)]
                .filter(Boolean)
                .join(" · ")}
            />
          ))}
        </ol>
      )}
      {more && (
        // The offset is what the server has sent, repeats included, not what is drawn.
        <button className="small" type="button" onClick={() => void load(filter, events?.length ?? 0)} disabled={busy}>
          Show more
        </button>
      )}
    </Page>
  );
}
