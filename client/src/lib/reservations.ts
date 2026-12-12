/**
 * Reservations: planning a camp, then packing for it (FR-RES-01, FR-RES-02).
 *
 * A reservation is an entity on the log: created whole, its event and dates
 * edited by field_changed, cancelled by a field. The gear list is edited one
 * line at a time, never as a whole list, so two devices each adding an extra
 * offline both land (FR-RES-07). Packing progress is not recorded anywhere. An
 * item is ticked off when it is out under the reservation's event, which replay
 * already knows, so two devices packing one camp agree after a sync and a reload
 * loses nothing.
 */
import {
  byName,
  compareNames,
  displayName,
  homeLabel,
  isPool,
  type Item,
  item,
  items,
  movable,
  nameOf,
  poolCounts,
  poolLots,
  resolveItem,
  unitsOf,
} from "./inventory";
import { eventNameKey, tidyName } from "./calendar";
import { correctEvent, refuseOverdraw } from "./movement";
import type { Fields, Movement, PoolLot, State } from "./replay";
import type { Store } from "./store";
import { localDate } from "./time";
import { newUlid } from "./ulid";

/** So many of a generic item, in place of named units (FR-RES-13). */
export interface GenericQuantity {
  item_id: string;
  quantity: number;
}

export interface Reservation {
  id: string;
  event: string;
  /** Calendar days, "YYYY-MM-DD". Text order is date order. */
  starts: string;
  ends: string;
  items: string[];
  generics: GenericQuantity[];
  cancelled?: boolean;
  added_at?: number;
  modified_at?: number;
  /** Who made it, set at replay from the creating event's actor (FR-RES-18). Absent on an old reservation. */
  created_by?: string;
}

export type ReservationInput = Pick<Reservation, "event" | "starts" | "ends" | "items" | "generics">;

/** The calendar day where the gear is, not where the server is (NFR-DATA-12). */
export const todayIso = (now: number, timeZone?: string): string => localDate(now, timeZone);

/** A saved reservation without its deleted gear; a merged item stands for its survivor (FR-RES-64). Mirrored by _as_read in views.py. */
function asRead(state: State, id: string, fields: Fields): Reservation {
  const r = { id, ...fields } as Reservation;
  const live = (itemId: string) => !state.item?.[resolveItem(state, itemId)]?.deleted;
  return {
    ...r,
    items: (r.items ?? []).filter(live),
    generics: (r.generics ?? []).filter((g) => live(g.item_id)),
  };
}

const byStart = (a: Reservation, b: Reservation) => a.starts.localeCompare(b.starts) || a.event.localeCompare(b.event);

/** Every reservation not cancelled. */
export const reservations = (state: State): Reservation[] =>
  Object.entries(state.reservation ?? {})
    .map(([id, fields]) => asRead(state, id, fields))
    .filter((r) => !r.cancelled)
    .sort(byStart);

export const reservation = (state: State, id: string): Reservation | undefined => {
  const fields = state.reservation?.[id];
  return fields && asRead(state, id, fields);
};

export const upcoming = (state: State, today: string): Reservation[] =>
  reservations(state).filter((r) => r.ends >= today);

/** Under way now, or starting within the next seven days: worth a tap from the locker's home screen (FR-RES-21). */
export const dueToPack = (state: State, today: string): Reservation[] =>
  upcoming(state, today).filter((r) => r.starts <= shiftIso(today, 7));

export const past = (state: State, today: string): Reservation[] =>
  reservations(state)
    .filter((r) => r.ends < today)
    .sort((a, b) => byStart(b, a));

/** Inclusive: two camps that share a day share the gear. */
export const overlaps = (a: Pick<Reservation, "starts" | "ends">, b: Pick<Reservation, "starts" | "ends">): boolean =>
  a.starts <= b.ends && b.starts <= a.ends;

export interface Conflict {
  /** The other reservation. */
  id: string;
  event: string;
  detail: string;
}

/** What we actually have of a generic: a pool's count owned (FR-INV-36), or unretired units. */
function stockOf(state: State, genericId: string): number {
  const generic = item(state, genericId);
  return generic && isPool(generic)
    ? poolCounts(generic).owned
    : unitsOf(state, genericId).filter((u) => !u.retired).length;
}

/**
 * Every generic id `draft` reserves, whether by count or by naming one of its units (FR-RES-15):
 * a draft that only names a unit must still be capacity-checked, not just one that reserves by count.
 */
function genericIdsOf(state: State, draft: ReservationInput): Set<string> {
  return new Set([
    ...draft.generics.map((g) => g.item_id),
    ...namedItems(state, draft)
      .map((id) => state.item?.[id]?.parent_id)
      .filter((id): id is string => Boolean(id)),
  ]);
}

/**
 * Other reservations this one cannot share the dates with (FR-RES-05). An item
 * named in both is a clash. A generic is a clash when everything reserved of it
 * on any one day, by count or by name, is more than we have unretired units
 * (FR-RES-15). Only reservations out on a short day are named, each with its own worst short day's count. One
 * entry per other reservation.
 */
export function conflicts(state: State, draft: ReservationInput, excludeId?: string): Conflict[] {
  const others = reservations(state).filter((r) => r.id !== excludeId && overlaps(r, draft));
  const found = new Map<string, string[]>();
  const add = (r: Reservation, detail: string) => found.set(r.id, [...(found.get(r.id) ?? []), detail]);

  for (const other of others) {
    const theirs = namedItems(state, other);
    const shared = namedItems(state, draft).filter((id) => theirs.includes(id));
    for (const id of shared) add(other, nameOf(state, id));
  }

  // Named units count once each, however many reservations name them; naming the same tent
  // twice is the item clash above, not a count one. Demand only rises on a start day, so the
  // busiest day is the draft's first or another's first within it; every short day is one of them.
  const days = [
    ...new Set([draft.starts, ...others.map((r) => (r.starts > draft.starts ? r.starts : draft.starts))]),
  ].sort();
  for (const genericId of genericIdsOf(state, draft)) {
    const owned = stockOf(state, genericId);
    const byCount = (r: ReservationInput) =>
      r.generics.filter((g) => g.item_id === genericId).reduce((n, g) => n + g.quantity, 0);
    const byName = (r: ReservationInput) =>
      namedItems(state, r).filter((id) => state.item?.[id]?.parent_id === genericId);
    const worst = new Map<string, number>();
    for (const day of days) {
      const onDay = others.filter((r) => r.starts <= day && day <= r.ends);
      const group: ReservationInput[] = [draft, ...onDay];
      const total = new Set(group.flatMap(byName)).size + group.reduce((n, r) => n + byCount(r), 0);
      if (total > owned) {
        for (const r of onDay)
          if (byCount(r) > 0 || byName(r).length > 0) worst.set(r.id, Math.max(worst.get(r.id) ?? 0, total));
      }
    }
    const name = nameOf(state, genericId);
    for (const other of others) {
      const n = worst.get(other.id);
      if (n !== undefined) add(other, `${n} × ${name}, we have ${owned}`);
    }
  }

  return [...found.entries()].map(([id, details]) => {
    const other = others.find((r) => r.id === id)!;
    return { id, event: other.event, detail: details.join(", ") };
  });
}

/** A generic the draft alone asks for more of than we have (FR-RES-59). */
export interface Shortfall {
  item_id: string;
  name: string;
  wanted: number;
  owned: number;
}

const wantedOf = (state: State, draft: ReservationInput, named: string[], genericId: string): number =>
  named.filter((id) => state.item?.[id]?.parent_id === genericId).length +
  draft.generics.filter((g) => g.item_id === genericId).reduce((n, g) => n + g.quantity, 0);

/**
 * Each generic the draft alone asks for more of than we have, by count and by name (FR-RES-59).
 * Editing a saved event, only a generic it asks more of than `saved` did counts. Twin of `over_stock` in conflicts.py.
 */
export function overStock(state: State, draft: ReservationInput, saved?: ReservationInput): Shortfall[] {
  const named = namedItems(state, draft);
  const savedNamed = saved ? namedItems(state, saved) : [];
  return [...genericIdsOf(state, draft)].flatMap((genericId) => {
    const owned = stockOf(state, genericId);
    const wanted = wantedOf(state, draft, named, genericId);
    const worse = !saved || wanted > wantedOf(state, saved, savedNamed, genericId);
    return wanted > owned && worse ? [{ item_id: genericId, name: nameOf(state, genericId), wanted, owned }] : [];
  });
}

/** The sentence the form shows when a draft alone asks for more than we have (FR-RES-60). */
export const describeOverStock = (short: Shortfall[]): string =>
  `More than we have: ${short.map((s) => `${s.wanted} × ${s.name}, we have ${s.owned}`).join("; ")}.`;

const DAY_MS = 24 * 60 * 60 * 1000;

function shiftIso(date: string, days: number): string {
  return new Date(new Date(`${date}T00:00:00Z`).getTime() + days * DAY_MS).toISOString().slice(0, 10);
}

/** Seven days either side (FR-RES-19). */
function nearWindow(r: Pick<Reservation, "starts" | "ends">): { starts: string; ends: string } {
  return { starts: shiftIso(r.starts, -7), ends: shiftIso(r.ends, 7) };
}

const shortDates = (r: Pick<Reservation, "starts" | "ends">): string =>
  r.starts === r.ends ? r.starts : `${r.starts} – ${r.ends}`;

export interface NearbyNote {
  event: string;
  detail: string;
}

/**
 * A line this draft shares with a camp nearby but not overlapping (FR-RES-19): its dates fall
 * within seven days either side of the draft's. Keyed by item id and by generic id. A named item
 * always earns a note, since it is one physical thing wanted twice; a generic earns one only when
 * the draft and that camp, added up by count or by name, would leave us short (FR-RES-15) — with
 * enough units, each camp still gets its own. Each near camp is weighed on its own: two camps a
 * fortnight apart never share gear with each other. Empty for nothing near; a hint before the
 * block, since an overlap is refused by `conflicts` instead. Twin of `nearby` in conflicts.py.
 */
export function nearby(state: State, draft: ReservationInput, excludeId?: string): Record<string, NearbyNote[]> {
  if (!draft.starts || !draft.ends) return {};
  const window = nearWindow(draft);
  const others = reservations(state).filter((r) => r.id !== excludeId && !overlaps(r, draft) && overlaps(r, window));
  const found: Record<string, NearbyNote[]> = {};
  const add = (id: string, other: Reservation) => {
    (found[id] ??= []).push({ event: other.event, detail: shortDates(other) });
  };

  for (const other of others) {
    const theirs = new Set(namedItems(state, other));
    for (const id of draft.items) if (theirs.has(id)) add(id, other);
  }

  for (const g of draft.generics) {
    const genericId = g.item_id;
    const owned = stockOf(state, genericId);
    const byCount = (r: ReservationInput) =>
      r.generics.filter((x) => x.item_id === genericId).reduce((n, x) => n + x.quantity, 0);
    const byName = (r: ReservationInput) =>
      namedItems(state, r).filter((id) => state.item?.[id]?.parent_id === genericId);
    for (const other of others) {
      if (byCount(other) === 0 && byName(other).length === 0) continue;
      const named = new Set([...byName(draft), ...byName(other)]);
      if (named.size + byCount(draft) + byCount(other) > owned) add(genericId, other);
    }
  }

  return found;
}

/** "Needed for Fall Camp, 2026-10-02 – 2026-10-04". Joins more than one nearby camp with "; ". */
export const nearbyLabel = (notes: NearbyNote[]): string =>
  `Needed for ${notes.map((n) => `${n.event}, ${n.detail}`).join("; ")}`;

export interface GenericProgress {
  generic: Item;
  quantity: number;
  done: number;
}

export interface Remaining {
  /** Named items not yet out under the event, ordered by home (FR-RES-06). */
  items: Item[];
  /** Named items already out under it: ticked off, and worth seeing (S-RES-04). */
  packed: Item[];
  generics: GenericProgress[];
}

/**
 * Out under a check-out that named this reservation (FR-RES-13). Not the event: an event name
 * repeats year to year, and would read next year's camp as already packed on day one. Gear at a
 * cleaner's home is not with the camp, so it is not packed (FR-RES-36).
 */
const wentOut = (it: Item, r: Pick<Reservation, "id">): boolean =>
  it.status === "out" && it.movement?.reservation_id === r.id;
const ticked = (it: Item, r: Pick<Reservation, "id">): boolean => wentOut(it, r) && !it.movement?.cleaner;

/** How much of a stack is out under the reservation, leaving out what is at someone's home unless homeToo. Mirrored by pool_out in views.py. */
const poolOut = (it: Item, r: Pick<Reservation, "id">, homeToo: boolean): number =>
  poolLots(it)
    .flatMap((o) => o.lots)
    .filter((l) => l.reservation_id === r.id && (homeToo || !l.cleaner))
    .reduce((n, l) => n + l.count, 0);

/** Out under the reservation and not at someone's home (FR-RES-36). Mirrored by pool_packed in views.py. */
const poolPacked = (it: Item, r: Pick<Reservation, "id">): number => poolOut(it, r, false);

/**
 * The items a reservation names, as they stand today: a merged duplicate means
 * its survivor (FR-INV-13), and a deleted record is not there at all
 * (FR-INV-32). Mirrored by named_items in views.py.
 */
const namedItems = (state: State, r: ReservationInput): string[] =>
  [...new Set(r.items.map((id) => resolveItem(state, id)))].filter((id) => !state.item?.[id]?.deleted);

/** What is still to pack. Derived from state alone: a scan anywhere ticks it here after sync. */
export function remaining(state: State, r: Reservation): Remaining {
  const byHome = (a: Item, b: Item) => homeLabel(state, a).localeCompare(homeLabel(state, b)) || byName(state)(a, b);
  const named = namedItems(state, r)
    .map((id) => (state.item?.[id] ? ({ id, ...state.item[id] } as Item) : undefined))
    .filter((it): it is Item => it !== undefined)
    .sort(byHome);
  const left = named.filter((it) => !ticked(it, r));
  const packed = named.filter((it) => ticked(it, r));

  const chosen = new Set(namedItems(state, r));
  const generics = r.generics.map((g) => {
    const generic = item(state, g.item_id) ?? ({ id: g.item_id, name: "(unknown item)" } as Item);
    if (isPool(generic)) {
      // The lots, not pool_reservations, which only ever grows and so still counts what came back.
      return { generic, quantity: g.quantity, done: Math.min(poolPacked(generic, r), g.quantity) };
    }
    // Any unretired unit of the generic counts, except one the reservation names: that one is its own line.
    const done = unitsOf(state, g.item_id).filter((u) => !u.retired && !chosen.has(u.id) && ticked(u, r)).length;
    return { generic, quantity: g.quantity, done: Math.min(done, g.quantity) };
  });

  return { items: left, packed, generics: generics.sort((a, b) => byName(state)(a.generic, b.generic)) };
}

export interface Outstanding {
  items: Item[];
  generics: { generic: Item; quantity: number; out: number }[];
}

/** What is still out under the event, at a cleaner's home or not. Mirrored by outstanding in views.py. */
export function outstanding(state: State, r: Reservation): Outstanding {
  const byHome = (a: Item, b: Item) => homeLabel(state, a).localeCompare(homeLabel(state, b)) || byName(state)(a, b);
  const items = namedItems(state, r)
    .map((id) => (state.item?.[id] ? ({ id, ...state.item[id] } as Item) : undefined))
    .filter((it): it is Item => it !== undefined && wentOut(it, r))
    .sort(byHome);

  const chosen = new Set(namedItems(state, r));
  const generics = r.generics.map((g) => {
    const generic = item(state, g.item_id) ?? ({ id: g.item_id, name: "(unknown item)" } as Item);
    const out = isPool(generic)
      ? poolOut(generic, r, true)
      : unitsOf(state, g.item_id).filter((u) => !u.retired && !chosen.has(u.id) && wentOut(u, r)).length;
    return { generic, quantity: g.quantity, out };
  });

  return { items, generics: generics.sort((a, b) => byName(state)(a.generic, b.generic)) };
}

export interface GearOut {
  /** Gear out under the reservation, at someone's home or not. */
  all: number;
  /** The part of it at someone's home. */
  home: number;
}

/**
 * How much of each reservation's gear is out under it: what its page counts as not returned
 * (FR-RES-41). Mirrored by out_under in views.py.
 */
export function outUnder(state: State, list: Reservation[]): Map<string, GearOut> {
  const lines = new Map(
    list.map((r) => [
      r.id,
      { named: new Set(namedItems(state, r)), generics: new Set(r.generics.map((g) => g.item_id)) },
    ]),
  );
  const found = new Map<string, GearOut>();
  const add = (id: string, count: number, home: boolean) => {
    const n = found.get(id) ?? { all: 0, home: 0 };
    n.all += count;
    if (home) n.home += count;
    found.set(id, n);
  };
  for (const r of list) {
    for (const g of r.generics) {
      const pool = item(state, g.item_id);
      if (!pool || !isPool(pool)) continue;
      for (const o of poolLots(pool))
        for (const l of o.lots) if (l.reservation_id === r.id) add(r.id, l.count, !!l.cleaner);
    }
  }
  for (const it of items(state)) {
    if (it.merged_into || isPool(it)) continue;
    const id = it.movement?.reservation_id;
    if (it.generic || it.status !== "out" || typeof id !== "string") continue;
    const line = lines.get(id);
    if (!line) continue;
    const unit = !!it.parent_id && line.generics.has(it.parent_id) && !it.retired;
    if (line.named.has(it.id) || unit) add(id, 1, !!it.movement?.cleaner);
  }
  return found;
}

/**
 * Gear the reservation needs that is at someone's home now (FR-RES-52): its named items under any
 * event (FR-RES-53), and its gear at someone's home under it. `homeUnder` is outUnder's home count.
 * Mirrored by at_home_count in views.py.
 */
export function atHomeCount(state: State, r: Reservation, homeUnder: number): number {
  let n = homeUnder;
  for (const id of namedItems(state, r)) {
    const it = item(state, id);
    if (it?.status !== "out" || !it.movement?.cleaner) continue;
    // Out under this reservation, it is already in homeUnder.
    if (it.movement.reservation_id !== r.id) n++;
  }
  return n;
}

export const isPacked = (rem: Remaining): boolean =>
  rem.items.length === 0 && rem.generics.every((g) => g.done >= g.quantity);

// --- actions -------------------------------------------------------------------------------

function actor(store: Store): string {
  const id = store.meta.user?.id;
  if (!id) throw new Error("not signed in");
  return id;
}

function clean(input: ReservationInput): ReservationInput {
  return {
    event: input.event.trim(),
    starts: input.starts,
    ends: input.ends,
    items: [...new Set(input.items)],
    generics: input.generics.filter((g) => g.quantity > 0),
  };
}

export async function createReservation(store: Store, input: ReservationInput): Promise<string> {
  const id = newUlid();
  await store.record({
    entity_type: "reservation",
    entity_id: id,
    type: "created",
    actor_id: actor(store),
    payload: { ...clean(input) },
  });
  return id;
}

/**
 * One field_changed per changed field, old value kept (FR-USR-05). The gear
 * list is the exception: it goes out as one event per line that moved.
 */
export async function updateReservation(store: Store, id: string, patch: Partial<ReservationInput>): Promise<void> {
  const before = reservation(store.state, id);
  if (!before) throw new Error("no such event");
  const next = clean({ ...before, ...patch });
  for (const field of ["event", "starts", "ends"] as const) {
    if (!(field in patch)) continue;
    const value = next[field];
    const old = before[field] ?? null;
    if (value === old) continue;
    await store.record({
      entity_type: "reservation",
      entity_id: id,
      type: "field_changed",
      actor_id: actor(store),
      payload: { field, value, old },
    });
  }
  if (patch.items) {
    const was = before.items ?? [];
    for (const gone of was.filter((x) => !next.items.includes(x))) await removeItem(store, id, gone);
    for (const fresh of next.items.filter((x) => !was.includes(x))) await addItem(store, id, fresh);
  }
  if (patch.generics) {
    const was = before.generics ?? [];
    for (const line of was.filter((g) => !next.generics.some((n) => n.item_id === g.item_id))) {
      await setQuantity(store, id, line.item_id, 0);
    }
    for (const line of next.generics) {
      const old = was.find((g) => g.item_id === line.item_id);
      if (old?.quantity !== line.quantity) await setQuantity(store, id, line.item_id, line.quantity);
    }
  }
}

// --- the gear list, one line at a time -------------------------------------------------------

function line(store: Store, id: string, type: string, payload: Record<string, unknown>) {
  if (!reservation(store.state, id)) throw new Error("no such event");
  return store.record({ entity_type: "reservation", entity_id: id, type, actor_id: actor(store), payload });
}

/** Name one more item. Already on the list is not an error; replay ignores the repeat. */
export const addItem = (store: Store, id: string, itemId: string) => line(store, id, "item_added", { item_id: itemId });

export const removeItem = (store: Store, id: string, itemId: string) =>
  line(store, id, "item_removed", { item_id: itemId });

/** How many of a generic (FR-RES-13). Zero drops the line. */
export const setQuantity = (store: Store, id: string, itemId: string, quantity: number) =>
  line(store, id, "quantity_changed", { item_id: itemId, quantity });

export type ListChange = { kind: "item"; item_id: string } | { kind: "quantity"; item_id: string; quantity: number };

/**
 * What a check-out under this camp's event has to add to the gear list, once it
 * has happened (FR-RES-07). Nothing, when the item is already named or fills a
 * generic line that had room. A unit whose full line it overflows raises that
 * line by one; a pool's line grows to what is packed for this camp; anything
 * else joins by name.
 */
export function extraChange(state: State, r: Reservation, itemId: string): ListChange | null {
  const id = resolveItem(state, itemId);
  const named = new Set(namedItems(state, r));
  if (named.has(id)) return null;
  const it = item(state, id);
  if (!it) return null;
  if (isPool(it)) {
    // A pool ticks off by count (FR-RES-13): the line grows to what is packed now, as remaining() counts it.
    const taken = poolPacked(it, r);
    const line = r.generics.find((g) => g.item_id === id);
    return taken > (line?.quantity ?? 0) ? { kind: "quantity", item_id: id, quantity: taken } : null;
  }
  const line = it.parent_id ? r.generics.find((g) => g.item_id === it.parent_id) : undefined;
  if (!line) return { kind: "item", item_id: id };
  const done = unitsOf(state, line.item_id).filter((u) => !named.has(u.id) && wentOut(u, r)).length;
  return done > line.quantity ? { kind: "quantity", item_id: line.item_id, quantity: line.quantity + 1 } : null;
}

/** Grow the gear list to match what went out. The movement itself is the caller's business. */
export async function addExtra(store: Store, id: string, itemId: string): Promise<void> {
  const r = reservation(store.state, id);
  if (!r) return;
  const change = extraChange(store.state, r, itemId);
  if (!change) return;
  if (change.kind === "item") await addItem(store, id, change.item_id);
  else await setQuantity(store, id, change.item_id, change.quantity);
}

/** A pool's counts out under this event's name by its last day, not packing a live reservation. Others' counts stay with them. */
export function unlinkedLots(state: State, r: Reservation, itemId: string): PoolLot[] {
  return ownLots(state, r, itemId).filter((lot) => todayIso(lot.at) <= r.ends);
}

/** A pool's counts out under this event's name, not already on it and not packing a live reservation. */
function ownLots(state: State, r: Reservation, itemId: string): PoolLot[] {
  const it = item(state, itemId);
  if (!it || !isPool(it)) return [];
  return poolLots(it)
    .flatMap((o) => o.lots)
    .filter((lot) => {
      if (lot.event === null || eventNameKey(lot.event) !== eventNameKey(r.event) || lot.reservation_id === r.id) {
        return false;
      }
      const packing = lot.reservation_id === null ? undefined : reservation(state, lot.reservation_id);
      return !packing || !!packing.cancelled;
    });
}

/**
 * The event a check-out under this name belongs to: a live reservation of that name, on its dates or
 * in the seven days before them, the window FR-RES-17 uses; else the latest one that ended in the
 * last seven days with its gear still out (FR-RES-39). Soonest first when several match.
 */
export function plannedFor(state: State, name: string | undefined | null, now: () => number): Reservation | undefined {
  const key = name ? eventNameKey(name) : "";
  if (!key) return undefined;
  const named = reservations(state).filter((r) => eventNameKey(r.event) === key);
  if (named.length === 0) return undefined;
  const today = todayIso(now());
  const current = named.find((r) => shiftIso(r.starts, -7) <= today && today <= r.ends);
  if (current) return current;
  const recent = named.filter((r) => r.ends < today && today <= shiftIso(r.ends, 7));
  if (recent.length === 0) return undefined;
  const out = idsWithGearOut(state);
  return recent.filter((r) => out.has(r.id)).sort((a, b) => b.ends.localeCompare(a.ends))[0];
}

/** The reservations some gear is still out under; gear at a cleaner's home is still out. One pass over the items. */
function idsWithGearOut(state: State): Set<string> {
  const found = new Set<string>();
  for (const it of movable(state)) {
    if (it.status === "out" && typeof it.movement?.reservation_id === "string") found.add(it.movement.reservation_id);
  }
  for (const it of items(state)) {
    if (!isPool(it)) continue;
    for (const o of poolLots(it)) for (const l of o.lots) if (l.reservation_id) found.add(l.reservation_id);
  }
  return found;
}

/** The reservation's gear once this item joins, for a clash check. */
function withGear(state: State, r: Reservation, itemId: string) {
  const id = resolveItem(state, itemId);
  const it = item(state, id);
  const lists = { items: r.items, generics: r.generics };
  if (!it || new Set(namedItems(state, r)).has(id)) return lists;
  const change = extraChange(state, r, id);
  if (isPool(it)) {
    if (change?.kind !== "quantity") return lists;
    const rest = r.generics.filter((g) => g.item_id !== id);
    return { items: r.items, generics: [...rest, { item_id: id, quantity: change.quantity }] };
  }
  const generics = change
    ? r.generics
    : r.generics.map((g) => (g.item_id === it.parent_id ? { ...g, quantity: g.quantity - 1 } : g));
  return { items: [...r.items, id], generics };
}

/**
 * A check-out joined this reservation after it ended: its end date moves out to today (FR-RES-39),
 * unless any added day would clash with another reservation (FR-RES-05), counting the gear that joins.
 */
export async function extendToToday(store: Store, id: string, itemId: string): Promise<void> {
  const r = reservation(store.state, id);
  const today = todayIso(store.now());
  if (!r || r.ends >= today) return;
  const draft = { ...r, ...withGear(store.state, r, itemId), starts: shiftIso(r.ends, 1), ends: today };
  if (conflicts(store.state, draft, id).length > 0) return;
  await updateReservation(store, id, { ends: today });
}

/**
 * A check-out under an event name no reservation takes makes one for today, today to today
 * (FR-RES-38). Two phones offline may each make one of the same name; that is left as it is.
 */
export async function makeEventToday(store: Store, name: string): Promise<string> {
  const today = todayIso(store.now());
  return createReservation(store, { event: tidyName(name), starts: today, ends: today, items: [], generics: [] });
}

/** Out, not packing this reservation, and checked out or handed over by its last day: It's with us can claim it (FR-RES-17). */
export function claimable(r: Reservation, it: Item): boolean {
  const m = it.movement as Movement | undefined;
  return it.status === "out" && !!m && m.reservation_id !== r.id && todayIso(m.at) <= r.ends;
}

/** Gear that is out but not packing this reservation. What this camp can claim (FR-RES-17). */
export function outElsewhere(state: State, r: Reservation): Item[] {
  const named = new Set(namedItems(state, r));
  return items(state)
    .filter((it) =>
      isPool(it)
        ? !it.merged_into && unlinkedLots(state, r, it.id).length > 0
        : !it.generic && !it.merged_into && !named.has(it.id) && claimable(r, it),
    )
    .sort(byName(state));
}

/** A group of gear out under one event; an empty label is gear out with no event. */
export interface OutGroup {
  label: string;
  items: Item[];
}

/** outElsewhere by the event each item is out under: no event first, then events by name. A pool is out under this one. */
export function groupOutElsewhere(state: State, r: Reservation): OutGroup[] {
  const none: Item[] = [];
  const byEvent = new Map<string, OutGroup>();
  for (const it of outElsewhere(state, r)) {
    const name = isPool(it) ? r.event : (it.movement?.event as string | undefined) ?? "";
    const key = eventNameKey(name);
    if (!key) {
      none.push(it);
      continue;
    }
    const group = byEvent.get(key) ?? { label: tidyName(name), items: [] };
    group.items.push(it);
    byEvent.set(key, group);
  }
  const events = [...byEvent.values()].sort((a, b) => compareNames(a.label, b.label));
  return [...(none.length ? [{ label: "", items: none }] : []), ...events];
}

/**
 * It went out before the plan did (FR-RES-17, S-RES-07). The movement's event is
 * corrected by an appended record, and the item joins the gear list. Nothing is
 * checked out or in.
 */
export async function linkOut(store: Store, id: string, itemId: string): Promise<void> {
  const r = reservation(store.state, id);
  if (!r) throw new Error("no such event");
  const it = item(store.state, resolveItem(store.state, itemId));
  if (!it) throw new Error("no such item");
  if (isPool(it)) {
    const lots = unlinkedLots(store.state, r, it.id);
    if (lots.length === 0) {
      const late = ownLots(store.state, r, it.id).length > 0;
      throw new Error(late ? "it went out after the event ended" : "it is not out");
    }
    for (const lot of lots) await correctEvent(store, it.id, lot.id, r.event, r.id);
    await addExtra(store, id, it.id);
    return;
  }
  const movement = it.movement as Movement | undefined;
  if (it.status !== "out" || !movement) throw new Error("it is not out");
  if (movement.reservation_id !== r.id && !claimable(r, it)) throw new Error("it went out after the event ended");
  if (movement.event !== r.event || movement.reservation_id !== r.id) {
    await correctEvent(store, it.id, movement.id, r.event, r.id);
  }
  await addExtra(store, id, it.id);
}

/** An event with gear out under it and no reservation to show it (FR-RES-28). */
export interface Unplanned {
  /** The event's eventNameKey and its first day out: one row, even when a name repeats. */
  key: string;
  event: string;
  starts: string;
  ends: string;
  items: Item[];
  pools: UnplannedPool[];
}

/** So many of a pool out under an unplanned event, whoever has them. */
export interface UnplannedPool {
  item: Item;
  count: number;
  /** The check-outs the count came from. */
  lots: string[];
}

/**
 * The day the item's current time out began (FR-RES-28). A transfer moves `since` on, so this is
 * read from the log: the first check-out after the last check-in. Older than the log reaches, the
 * current movement's own day.
 */
function outSince(store: Store, it: Item, m: Movement): string {
  const moves = store.eventsFor("item", it.id).filter((e) => e.type === "checked_out" || e.type === "checked_in");
  const lastIn = moves.map((e) => e.type).lastIndexOf("checked_in");
  const first = moves[lastIn + 1];
  return todayIso(first?.type === "checked_out" ? first.effective_at : m.at);
}

interface Batch {
  key: string;
  event: string;
  first: string;
  items: Item[];
  pools: UnplannedPool[];
}

interface OutUnder {
  it: Item;
  day: string;
  event: string;
  /** Set for a pool. */
  lot?: PoolLot;
}

const UNPLANNED = "unplanned events";

/**
 * Gear out under an event name that no live reservation of that name accounts for. A reservation
 * accounts for gear packing it, and for gear that went out on its dates or in the seven days before
 * them: It's with us there links it (FR-RES-17). A pool counts by its lots. Within a name, a gap of
 * more than seven days between days out starts a new batch, so gear still out from last year is
 * not dated with this year's (FR-RES-33).
 */
function batches(store: Store): Batch[] {
  return store.memo(UNPLANNED, () => {
    const state = store.state;
    const live = reservations(state);
    const liveIds = new Set(live.map((r) => r.id));
    const byName = new Map<string, OutUnder[]>();
    const add = (it: Item, day: string, name: string, lot?: PoolLot) => {
      const key = eventNameKey(name);
      if (live.some((r) => eventNameKey(r.event) === key && shiftIso(r.starts, -7) <= day && day <= r.ends)) return;
      byName.set(key, [...(byName.get(key) ?? []), { it, day, event: tidyName(name), lot }]);
    };
    for (const it of movable(state)) {
      const m = it.movement as Movement | undefined;
      if (it.status !== "out" || it.merged_into || !m || typeof m.event !== "string" || !tidyName(m.event)) continue;
      if (typeof m.reservation_id === "string" && liveIds.has(m.reservation_id)) continue;
      add(it, outSince(store, it, m), m.event);
    }
    for (const it of items(state)) {
      if (!isPool(it) || it.merged_into) continue;
      for (const lot of poolLots(it).flatMap((o) => o.lots)) {
        if (!lot.event || !tidyName(lot.event)) continue;
        if (lot.reservation_id !== null && liveIds.has(lot.reservation_id)) continue;
        add(it, todayIso(lot.at), lot.event, lot);
      }
    }

    const found: Batch[] = [];
    for (const [name, out] of byName) {
      let batch: Batch | undefined;
      let last = "";
      for (const o of out.sort((a, b) => a.day.localeCompare(b.day))) {
        if (!batch || o.day > shiftIso(last, 7)) {
          batch = { key: `${name}\n${o.day}`, event: o.event, first: o.day, items: [], pools: [] };
          found.push(batch);
        }
        if (!o.lot) batch.items.push(o.it);
        else {
          const line = batch.pools.find((p) => p.item.id === o.it.id);
          if (line) {
            line.count += o.lot.count;
            line.lots.push(o.lot.id);
          } else batch.pools.push({ item: o.it, count: o.lot.count, lots: [o.lot.id] });
        }
        last = o.day;
      }
    }
    for (const b of found) {
      b.items.sort((x, y) => compareNames(displayName(state, x), displayName(state, y)));
      b.pools.sort((x, y) => compareNames(displayName(state, x.item), displayName(state, y.item)));
    }
    return found;
  });
}

/**
 * Events with gear out under them and no reservation to show it (FR-RES-28), one row per batch.
 * Dates are a calendar event of that name that covers the first day out or starts within seven
 * days of it, else first day out to today, and never end before today: the gear is still out
 * (FR-RES-32). Soonest first.
 */
export function unplanned(store: Store, now: number): Unplanned[] {
  const today = todayIso(now);
  return batches(store)
    .map((b) => {
      const name = b.key.split("\n")[0];
      const listed = (store.meta.calendar_events ?? [])
        .filter((e) => eventNameKey(e.summary) === name && e.ends >= b.first && e.starts <= shiftIso(b.first, 7))
        .sort((x, y) => x.starts.localeCompare(y.starts))[0];
      const ends = listed?.ends ?? b.first;
      return {
        key: b.key,
        event: listed ? tidyName(listed.summary) : b.event,
        starts: listed?.starts ?? b.first,
        ends: today > ends ? today : ends,
        items: b.items,
        pools: b.pools,
      };
    })
    .sort((a, b) => a.starts.localeCompare(b.starts) || a.event.localeCompare(b.event));
}

export type ReserveOutcome =
  | { kind: "gone" }
  /** `unlinked` failed to link; `error` is the first reason, set only when none linked. */
  | { kind: "made"; id: string; unlinked: string[]; error?: string };

/**
 * One tap: a reservation for an event that has none, holding the gear out under it, each item
 * linked as FR-RES-17 does (FR-RES-31). Read again from state, so gear back since the list was
 * drawn is left off. An item that fails to link stays on the list, unpacked, and is returned so
 * the reservation page can say so. Gone when there is nothing left to reserve.
 */
export async function reserveFromEvent(store: Store, key: string, now: number): Promise<ReserveOutcome> {
  const u = unplanned(store, now).find((x) => x.key === key);
  if (!u) return { kind: "gone" };
  const id = await createReservation(store, {
    event: u.event,
    starts: u.starts,
    ends: u.ends,
    items: u.items.map((it) => it.id),
    generics: u.pools.map((p) => ({ item_id: p.item.id, quantity: p.count })),
  });
  const unlinked: string[] = [];
  let error: string | undefined;
  const link = async (itemId: string, how: () => Promise<unknown>) => {
    try {
      await how();
    } catch (e) {
      unlinked.push(itemId);
      error ??= e instanceof Error ? e.message : "Could not link it";
    }
  };
  for (const it of u.items) await link(it.id, () => linkOut(store, id, it.id));
  // Only this row's counts: the same name from last year is its own row (FR-RES-33).
  for (const p of u.pools) {
    await link(p.item.id, async () => {
      for (const lot of p.lots) await correctEvent(store, p.item.id, lot, u.event, id);
    });
  }
  return unlinked.length === u.items.length + u.pools.length
    ? { kind: "made", id, unlinked, error }
    : { kind: "made", id, unlinked };
}

/**
 * Take `count` off a pool's line for this camp (FR-RES-13, FR-OUT-22). A pool moves by count,
 * not by holder, so this does not go through movement.ts's checkOut: that refuses a generic
 * outright (FR-INV-21), and a pool is always one.
 */
export async function checkOutPoolLine(store: Store, r: Reservation, itemId: string, count: number): Promise<void> {
  if (!(count > 0)) return;
  const it = item(store.state, itemId);
  if (it?.retired) throw new Error("retired items cannot be checked out");
  if (it) refuseOverdraw(it, count);
  await store.record({
    entity_type: "item",
    entity_id: itemId,
    type: "checked_out",
    actor_id: actor(store),
    payload: { holder_id: actor(store), count, event: r.event, reservation_id: r.id },
  });
}

export async function cancelReservation(store: Store, id: string): Promise<void> {
  if (!reservation(store.state, id)) throw new Error("no such event");
  await store.record({
    entity_type: "reservation",
    entity_id: id,
    type: "field_changed",
    actor_id: actor(store),
    payload: { field: "cancelled", value: true, old: null },
  });
}
