/**
 * Check-out, check-in, transfer, and the notes that ride on them. Each is one
 * or two events on the store. Nothing here talks to the server; the caller
 * syncs afterwards (FR-OFF-03).
 */
import { seen } from "./actions";
import { aliases, isPool, item, type Item, poolCounts, poolLots, returnFrom } from "./inventory";
import * as notes from "./notes";
import type { Log } from "./record";
import { eventNameKey, tidyName } from "./calendar";
import { addExtra, extendToToday, makeEventToday, plannedFor, removeItem, reservation } from "./reservations";
import {
  cleanerKey,
  endCleaning,
  type Movement,
  type Note,
  type PoolLot,
  type ReplayEvent,
  replayOrder,
  returnLots,
  startCleaning,
  type State,
} from "./replay";
import { eventAsked, setSessionEvent, settleWaiting, waitingIds } from "./session";
import type { MoveSession, Store } from "./store";
import { localDate } from "./time";
import { isWeight, lastReading, type Weight, weighing } from "./weighing";

export interface MoveOptions {
  /** The session's event name (FR-OUT-05). */
  event?: string;
  /** The reservation this check-out packs (FR-RES-13). Only a check-out that carries it counts
   * toward that reservation's progress; the event name alone is not enough (it repeats year to year). */
  reservation_id?: string;
  /** Made while packing a reservation, so it leaves the plain session's clock alone (FR-RES-25). */
  packing?: boolean;
  /** Made before the plain session's event was answered (FR-OUT-05). See `Session`. */
  waits?: boolean;
}

/** A cleaner's name, trimmed; blank is an error. */
function cleanerName(cleaner: string): string {
  const name = cleaner.trim();
  if (!name) throw new Error("say who is taking it home");
  return name;
}

function actor(store: Store): string {
  const id = store.meta.user?.id;
  if (!id) throw new Error("not signed in");
  return id;
}

function current(store: Store, itemId: string): Item {
  const it = item(store.state, itemId);
  if (!it) throw new Error("no such item");
  // A generic is a name several things share; the unit in your hand is what moves (FR-INV-21).
  if (it.generic) throw new Error("a generic item does not move; its units do");
  return it;
}

/**
 * A plain check-out under an event's name belongs to that event when one is planned (FR-OUT-45); when
 * none is, one is made for today (FR-RES-38). The reservation is stamped on the move, and the gear
 * joins its list once the move is made.
 */
async function planned(store: Store, options: MoveOptions) {
  if (options.reservation_id || options.packing || options.waits)
    return { id: options.reservation_id ?? null, extra: false };
  const name = options.event ? tidyName(options.event) : "";
  if (!name) return { id: null, extra: false };
  const r = plannedFor(store.state, name, () => store.now());
  return { id: r?.id ?? (await makeEventToday(store, name)), extra: true };
}

/** The gear joins the reservation's list, and an ended reservation runs to today (FR-RES-39). */
async function join(store: Store, reservationId: string, itemId: string) {
  await extendToToday(store, reservationId, itemId);
  await addExtra(store, reservationId, itemId);
}

/** Every move goes through here. One given `session` keeps a running plain session going (FR-OUT-38). */
async function move(
  store: Store,
  itemId: string,
  type: string,
  payload: Record<string, unknown>,
  session?: MoveSession,
) {
  return store.record({ entity_type: "item", entity_id: itemId, type, actor_id: actor(store), payload }, session);
}

/** Take it. The holder is whoever is signed in (FR-OUT-04). */
export async function checkOut(store: Store, itemId: string, options: MoveOptions = {}) {
  const it = current(store, itemId);
  if (it.retired) throw new Error("retired items cannot be checked out");
  if (it.merged_into) throw new Error("merged into another item");
  if (it.status === "out") throw new Error("already out; transfer it instead");
  const link = await planned(store, options);
  const movement = await move(
    store,
    itemId,
    "checked_out",
    {
      holder_id: actor(store),
      event: options.event?.trim() || null,
      reservation_id: link.id,
    },
    plainSession(options),
  );
  if (link.extra && link.id) await join(store, link.id, itemId);
  if (options.waits && !options.packing) await takeAnswer(store, movement.id, itemId);
  return movement;
}

/**
 * A waiting check-out that found the session already answered, by a tab whose settings this one had
 * not seen, takes the answer as if it had waited for it.
 */
async function takeAnswer(store: Store, movementId: string, itemId: string) {
  if (store.meta.session_waiting !== undefined || !eventAsked(store.meta, store.now())) return;
  const event = store.meta.session_event;
  if (event) await answerMove(store, event, movementId, itemId);
}

/**
 * A move made before its event was known takes it, as if it had been given first: corrected to the
 * event by id and linked to its reservation, found or made for today, and the gear joins that list
 * (FR-OUT-45, FR-RES-38). A move that already reads so is not corrected again.
 */
async function answerMove(store: Store, event: string, movementId: string, itemId: string) {
  const link = await planned(store, { event });
  const now = readingOf(store, itemId, movementId);
  if (now?.event !== event || now.reservation_id !== link.id) {
    await correctEvent(store, itemId, movementId, event, link.id);
  }
  if (link.id) await join(store, link.id, itemId);
}

/** What a move the item is still out under reads now: a single item's movement, or a pool's lot. */
function readingOf(store: Store, itemId: string, movementId: string) {
  const it = item(store.state, itemId);
  if (!it) return undefined;
  if (isPool(it))
    return poolLots(it)
      .flatMap((held) => held.lots)
      .find((lot) => lot.id === movementId);
  return it.movement?.id === movementId ? it.movement : undefined;
}

/** The check-outs a pool's return would use up, as replay takes them off the holder's lots. */
function usedUp(it: Item, holder: string, count: number, cleaner?: string): string[] {
  const lots = it.pool_lots?.[holder] ?? [];
  const before = it.pool_out?.[holder] ?? 0;
  const left = before > count ? returnLots(lots, before, count, cleaner) : [];
  return lots.filter((lot) => !left.some((l) => l.id === lot.id)).map((lot) => lot.id);
}

const SPLIT = "split";

/**
 * The waiting list's view of a pool's send-home or return from home: when it splits a lot, the part
 * that moves takes the new event's id, and still waits if the lot it came from does (FR-OUT-05).
 */
function splitting(lots: PoolLot[] | undefined, apply: (lots: PoolLot[], newId: string) => PoolLot[]) {
  const after = lots ? apply(lots, SPLIT) : [];
  const i = after.findIndex((l) => l.id === SPLIT);
  return i > 0 ? { splits: after[i - 1]!.id } : undefined;
}

/** What a check-out tells the plain session; nothing while packing. */
function plainSession(options: MoveOptions): MoveSession | undefined {
  if (options.packing) return undefined;
  return options.waits ? { waits: true } : { event: options.event?.trim() || null };
}

export interface CheckInOptions extends MoveOptions {
  /** What weighed gear reads now (FR-INV-67). Null is Unknown, which clears what is left (FR-INV-78). Left out, none is recorded. */
  weight?: Weight | null;
  /** The last reading still holds: record it again as current (FR-INV-77). */
  keep?: boolean;
}

/** Anyone can bring anything back (FR-OUT-08). */
export async function checkIn(store: Store, itemId: string, options: CheckInOptions = {}) {
  const it = current(store, itemId);
  if (it.status !== "out") throw new Error("already in");
  if (options.keep && !lastReading(store.state, it))
    throw new Error("There is no weight to keep. Weigh it or tap Unknown.");
  const movement = await move(
    store,
    itemId,
    "checked_in",
    {},
    options.packing ? undefined : { ends: [it.movement!.id] },
  );
  await seen(store, itemId);
  if (weighing(store.state, it)) {
    const reading = options.keep ? lastReading(store.state, it) : null;
    if (reading?.full) await refill(store, itemId);
    else if (reading) await weigh(store, itemId, { value: reading.value, unit: reading.unit });
    else if (options.weight !== undefined) await weigh(store, itemId, options.weight);
  }
  return movement;
}

function weighable(store: Store, itemId: string): Item {
  const it = current(store, itemId);
  if (!weighing(store.state, it)) throw new Error("set its empty weight and capacity first");
  return it;
}

/** What it weighs now, as typed; null is Unknown, no scale (FR-INV-64, FR-INV-67, FR-INV-68). */
export async function weigh(store: Store, itemId: string, weight: Weight | null) {
  weighable(store, itemId);
  if (weight !== null && !isWeight(weight)) throw new Error("enter a weight of zero or more");
  const payload = weight ? { value: weight.value, unit: weight.unit } : { value: null };
  return move(store, itemId, "weighed", payload);
}

/** It is full again (FR-INV-65). */
export async function refill(store: Store, itemId: string) {
  weighable(store, itemId);
  return move(store, itemId, "refilled", {});
}

function poolItem(store: Store, itemId: string): Item {
  const it = item(store.state, itemId);
  if (!it) throw new Error("no such item");
  if (!isPool(it)) throw new Error("not a pool");
  return it;
}

export interface PoolCheckOutOptions extends MoveOptions {
  count: number;
}

export interface PoolCheckInOptions {
  count: number;
  /** Return on someone else's behalf (FR-OUT-23). Defaults to the actor when omitted. */
  holder_id?: string;
  /** Whose share of the pool is coming back (FR-OUT-47). It comes off that cleaner's lots first. */
  cleaner?: string;
  packing?: boolean;
}

/** Refuse taking more of a pool than this device shows in (FR-OUT-55). */
export function refuseOverdraw(it: Item, count: number) {
  const have = Math.max(0, poolCounts(it).in);
  if (count > have) throw new Error(`only ${have} in`);
}

/**
 * Take some of a pool (FR-OUT-22): several people may have some out at once,
 * against an event like any check-out. More than are in is refused (FR-OUT-55).
 */
export async function checkOutPool(store: Store, itemId: string, options: PoolCheckOutOptions) {
  const it = poolItem(store, itemId);
  if (it.retired) throw new Error("retired items cannot be checked out");
  if (!Number.isInteger(options.count) || options.count < 1) throw new Error("pick a count of at least 1");
  refuseOverdraw(it, options.count);
  const link = await planned(store, options);
  const movement = await move(
    store,
    itemId,
    "checked_out",
    {
      holder_id: actor(store),
      count: options.count,
      event: options.event?.trim() || null,
      reservation_id: link.id,
    },
    plainSession(options),
  );
  if (link.extra && link.id) await join(store, link.id, itemId);
  if (options.waits && !options.packing) await takeAnswer(store, movement.id, itemId);
  return movement;
}

/**
 * Return some of a pool (FR-OUT-23): what is left over stays against the holder's name. Anyone
 * can return another's, named by `holder_id`; it defaults to whoever is signed in. Returning more
 * than that holder has out is refused; replay would drop the excess (FR-INV-83).
 */
export async function checkInPool(store: Store, itemId: string, options: PoolCheckInOptions) {
  const it = poolItem(store, itemId);
  if (!Number.isInteger(options.count) || options.count < 1) throw new Error("pick a count of at least 1");
  const holder = options.holder_id ?? actor(store);
  const has = poolCounts(it).out.find((o) => o.holder_id === holder)?.count ?? 0;
  if (has === 0) throw new Error(`nothing out to ${holder}`);
  if (options.count > has) throw new Error(`only ${has} out to ${holder}`);
  const payload: Record<string, unknown> = { count: options.count };
  if (holder !== actor(store)) payload.holder_id = holder;
  if (options.cleaner !== undefined) payload.cleaner = cleanerName(options.cleaner);
  const ends = usedUp(it, holder, options.count, payload.cleaner as string | undefined);
  return move(store, itemId, "checked_in", payload, options.packing ? undefined : { ends });
}

/**
 * The reservations of the gear the signed-in person checked in earlier today (FR-OUT-59): each check-in's
 * last check-out before it, as it now reads. A pool counts only what came off their own count.
 */
const checkedInFromToday = (store: Store): string[] => {
  const me = actor(store);
  const today = localDate(store.now());
  return store.memo(`checked-in-today:${me}:${today}`, () => {
    const corrected = knownCorrections(store);
    const log = store.known
      .filter((e) => e.entity_type === "item" && (e.type === "checked_out" || e.type === "checked_in"))
      .sort(replayOrder);
    const found: string[] = [];
    log.forEach((e, i) => {
      if (e.type !== "checked_in" || e.actor_id !== me || localDate(e.effective_at) !== today) return;
      const pool = e.payload.count != null;
      if (pool && e.payload.holder_id && e.payload.holder_id !== me) return;
      for (let j = i - 1; j >= 0; j--) {
        const o = log[j]!;
        if (o.entity_id !== e.entity_id || o.type !== "checked_out") continue;
        if (pool && o.payload.holder_id !== me) continue;
        const r = reading(o, corrected).reservation_id;
        if (r) found.push(r);
        break;
      }
    });
    return found;
  });
};

/** Whose counts a return of `count` would come off, with nobody picked (FR-OUT-59). */
export const returnPlan = (store: Store, it: Item, count: number) =>
  returnFrom(store.state, it, actor(store), count, checkedInFromToday(store));

/**
 * Return some of a pool without saying whose (FR-OUT-58): one check-in per holder, split by returnPlan
 * (FR-OUT-59). More than is out is refused.
 */
export async function checkInPoolFromAnyone(
  store: Store,
  itemId: string,
  options: { count: number; packing?: boolean },
) {
  const it = poolItem(store, itemId);
  if (!Number.isInteger(options.count) || options.count < 1) throw new Error("pick a count of at least 1");
  const out = poolCounts(it).out.reduce((n, o) => n + o.count, 0);
  if (out === 0) throw new Error("nothing out");
  if (options.count > out) throw new Error(`only ${out} out`);
  const moves = [];
  for (const share of returnPlan(store, it, options.count)) {
    const held = poolCounts(poolItem(store, itemId)).out.find((o) => o.holder_id === share.holder_id)?.count ?? 0;
    const count = Math.min(share.count, held);
    if (count > 0)
      moves.push(await checkInPool(store, itemId, { count, holder_id: share.holder_id, packing: options.packing }));
  }
  return moves;
}

export interface BackFromCleaning {
  /** A pool only: whose share, how many, and which Scouter's it was. */
  cleaner?: string;
  count?: number;
  holder_id?: string;
}

/**
 * Gear sent home is back with the Scouter who sent it home (FR-OUT-51). They still hold it; the person no
 * longer does. A single item needs no detail; a pool names the person and a count.
 */
export async function backFromCleaning(store: Store, itemId: string, options: BackFromCleaning = {}) {
  const found = item(store.state, itemId);
  if (!found) throw new Error("no such item");
  const it = isPool(found) ? found : current(store, itemId);
  const payload: Record<string, unknown> = {};
  let session: MoveSession | undefined;
  if (isPool(it)) {
    const held = poolLots(it).find((o) => o.holder_id === (options.holder_id ?? actor(store)));
    const key = cleanerKey(options.cleaner ?? "");
    const has = (held?.lots ?? [])
      .filter((l) => l.cleaner && cleanerKey(l.cleaner) === key)
      .reduce((n, l) => n + l.count, 0);
    if (!key || has === 0) throw new Error("no one by that name has any of it");
    const count = options.count ?? has;
    if (!Number.isInteger(count) || count < 1) throw new Error("pick a count of at least 1");
    if (count > has) throw new Error(`only ${has} at ${options.cleaner!.trim()}`);
    payload.cleaner = options.cleaner!.trim();
    payload.count = count;
    if (options.holder_id && options.holder_id !== actor(store)) payload.holder_id = options.holder_id;
    const cleaner = payload.cleaner as string;
    const lots = it.pool_lots?.[options.holder_id ?? actor(store)];
    session = splitting(lots, (all, id) => endCleaning(all, count, cleaner, id));
  } else if (it.status !== "out" || !it.movement?.cleaner) {
    throw new Error("not sent home");
  }
  return move(store, itemId, "cleaning_ended", payload, session);
}

export interface SendItemHome {
  cleaner: string;
  /** Made while packing a reservation, so it leaves the plain session's clock alone (FR-RES-25). */
  packing?: boolean;
}

/**
 * A single item that is out goes home with someone (FR-OUT-46). It stays out to its holder under the same
 * check-out, so days out, the event and any open double check-out are untouched; only the name is added.
 */
export async function sendItemHome(store: Store, itemId: string, options: SendItemHome) {
  const it = current(store, itemId);
  if (it.retired) throw new Error("retired items cannot be checked out");
  if (it.merged_into) throw new Error("merged into another item");
  const previous = it.movement as Movement | undefined;
  if (it.status !== "out" || !previous) throw new Error("not out; check it out instead");
  const name = cleanerName(options.cleaner);
  if (previous.cleaner) throw new Error("already at someone's home");
  return move(
    store,
    itemId,
    "cleaning_started",
    { cleaner: name, movement_id: previous.id },
    options.packing ? undefined : {},
  );
}

export interface SendHome {
  cleaner: string;
  count: number;
  holder_id?: string;
}

/**
 * Part of a pool that is out goes home with someone (FR-OUT-46). It stays out to its Scouter under its event;
 * only the name is added. The count comes from what that Scouter has out and not already at someone's home.
 */
export async function sendHomeFromPool(store: Store, itemId: string, options: SendHome) {
  const it = poolItem(store, itemId);
  const name = cleanerName(options.cleaner);
  const holder = options.holder_id ?? actor(store);
  const has = (poolLots(it).find((o) => o.holder_id === holder)?.lots ?? [])
    .filter((l) => !l.cleaner)
    .reduce((n, l) => n + l.count, 0);
  if (!Number.isInteger(options.count) || options.count < 1) throw new Error("pick a count of at least 1");
  if (options.count > has) throw new Error(`only ${has} out that could go home`);
  const payload: Record<string, unknown> = { cleaner: name, count: options.count };
  if (holder !== actor(store)) payload.holder_id = holder;
  const session = splitting(it.pool_lots?.[holder], (lots, id) => startCleaning(lots, options.count, name, id));
  return move(store, itemId, "cleaning_started", payload, session);
}

/** How many are in right now, with an optional reason (FR-INV-35). What is already out is untouched; anyone signed in may record one. */
export async function recount(store: Store, itemId: string, count: number, reason?: string) {
  poolItem(store, itemId);
  if (!Number.isInteger(count) || count < 0) throw new Error("pick a count of zero or more");
  const why = reason?.trim();
  return move(store, itemId, "recounted", why ? { count, reason: why } : { count });
}

export interface PoolMissingOptions {
  count: number;
  /** Whose count it was; defaults to the actor (FR-INV-46). */
  holder_id?: string;
  /** Whose share of the pool it was (FR-OUT-47). It comes off that cleaner's lots first. */
  cleaner?: string;
}

/**
 * Some of a pool that is out cannot be found (FR-INV-46). It comes off the holder's count and stays owned.
 * More than the holder has out is refused; replay would clamp it, but the person should hear it.
 */
export async function markPoolMissing(store: Store, itemId: string, options: PoolMissingOptions) {
  const it = poolItem(store, itemId);
  if (!Number.isInteger(options.count) || options.count < 1) throw new Error("pick a count of at least 1");
  const holder = options.holder_id ?? actor(store);
  const has = poolCounts(it).out.find((o) => o.holder_id === holder)?.count ?? 0;
  if (has === 0) throw new Error(`nothing out to ${holder}`);
  if (options.count > has) throw new Error(`only ${has} out to ${holder}`);
  const payload: Record<string, unknown> = { count: options.count };
  if (holder !== actor(store)) payload.holder_id = holder;
  if (options.cleaner !== undefined) payload.cleaner = cleanerName(options.cleaner);
  return move(store, itemId, "pool_missing", payload);
}

/** A count of a pool's missing gear turned up and goes back in (FR-INV-47). Anyone signed in may record one. */
export async function markPoolFound(store: Store, itemId: string, count: number) {
  const it = poolItem(store, itemId);
  if (!Number.isInteger(count) || count < 1) throw new Error("pick a count of at least 1");
  const missing = poolCounts(it).missing;
  if (missing === 0) throw new Error("none of it is missing");
  if (count > missing) throw new Error(`only ${missing} missing`);
  return move(store, itemId, "pool_found", { count });
}

/** A count of a pool's missing gear is written off for good (FR-INV-49). It leaves the quantity owned. */
export async function writeOffPool(store: Store, itemId: string, count: number, reason?: string) {
  const it = poolItem(store, itemId);
  if (!Number.isInteger(count) || count < 1) throw new Error("pick a count of at least 1");
  const missing = poolCounts(it).missing;
  if (missing === 0) throw new Error("none of it is missing");
  if (count > missing) throw new Error(`only ${missing} missing`);
  const why = reason?.trim();
  return move(store, itemId, "pool_written_off", why ? { count, reason: why } : { count });
}

export interface TransferOptions extends MoveOptions {
  /** Who gets it (FR-OUT-26). Defaults to whoever is signed in: a take-over (FR-OUT-12). */
  to?: string;
}

/**
 * Move something that is out to a new holder: the signed-in person by default (FR-OUT-12), or
 * another member (FR-OUT-26). Names the check-out it replaces, so replay knows it is not a
 * conflict. Carries the reservation like a check-out does: gear never returned from the last trip
 * is packed for this one by transfer (FR-RES-22). Gear at a cleaner's home stays there with the new holder, under
 * its event and reservation; replay carries the cleaner across. So does a transfer made before the plain session's
 * event is answered, so nothing drops off an event's list (FR-OUT-56).
 */
export async function transfer(store: Store, itemId: string, options: TransferOptions = {}) {
  const it = current(store, itemId);
  if (it.retired) throw new Error("retired items cannot be checked out");
  if (it.merged_into) throw new Error("merged into another item");
  const previous = it.movement as Movement | undefined;
  if (it.status !== "out" || !previous) throw new Error("not out; check it out instead");
  const to = options.to ?? actor(store);
  if (to === it.holder_id) throw new Error("they already have it");
  if (previous.cleaner || options.waits) {
    // At a cleaner's home it is still the event's gear (FR-OUT-46): event and reservation carry over.
    return move(
      store,
      itemId,
      "checked_out",
      {
        holder_id: to,
        event: previous.event ?? null,
        reservation_id: previous.reservation_id ?? null,
        supersedes: previous.id,
      },
      options.packing ? undefined : { supersedes: previous.id },
    );
  }
  const link = await planned(store, options);
  const movement = await move(
    store,
    itemId,
    "checked_out",
    {
      holder_id: to,
      event: options.event?.trim() || null,
      supersedes: previous.id,
      reservation_id: link.id,
    },
    options.packing ? undefined : { event: options.event?.trim() || null, supersedes: previous.id },
  );
  if (link.extra && link.id) await join(store, link.id, itemId);
  return movement;
}

const onItem = (itemId: string) => ({ entity_type: "item", entity_id: itemId });

/** The original stays in the log; the item shows the new text (FR-OUT-16). */
export const correctNote = (store: Store, itemId: string, noteId: string, text: string) =>
  notes.correctNote(store, onItem(itemId), noteId, text);

/** Gone from the item, still in the log (FR-OUT-21). */
export const deleteNote = (store: Store, itemId: string, noteId: string) =>
  notes.deleteNote(store, onItem(itemId), noteId);

/**
 * The event a movement was recorded under, put right (FR-RES-17), and the reservation it now
 * packs, if any. Appended, the same shape as a note correction: the movement itself is never
 * rewritten (FR-OUT-16).
 */
export async function correctEvent(
  store: Store,
  itemId: string,
  movementId: string,
  event: string | null,
  reservationId?: string | null,
  session?: MoveSession,
) {
  const it = item(store.state, itemId);
  if (!it) throw new Error("no such item");
  return store.record(
    {
      entity_type: "item",
      entity_id: itemId,
      type: "event_corrected",
      actor_id: actor(store),
      payload: { movement_id: movementId, event: event?.trim() || null, reservation_id: reservationId ?? null },
    },
    session,
  );
}

/**
 * Put right the event the item is out under (FR-OUT-41). A move linked to a reservation relinks to the
 * reservation of the new name, made for today when none takes it, as a check-out would (FR-RES-38).
 * The old reservation keeps its dates, but loses the item when only this check-out added it to the
 * list. Nothing is relinked for "no event", or for a move no reservation took.
 */
export async function changeEvent(store: Store, itemId: string, name: string | null) {
  const it = current(store, itemId);
  const m = it.movement as Movement | undefined;
  if (it.status !== "out" || !m) throw new Error("only gear that is out has an event to correct");
  const event = name ? tidyName(name) : "";
  const old = typeof m.reservation_id === "string" ? m.reservation_id : null;
  // Corrected by hand, a waiting check-out has its event: a later answer must not overwrite it.
  const settles = store.meta.session_waiting?.includes(m.id) ? { ends: [m.id] } : undefined;
  if (!old) return correctEvent(store, itemId, m.id, event || null, null, settles);
  const matched = event ? plannedFor(store.state, event, () => store.now())?.id : undefined;
  const target = event ? matched ?? (await makeEventToday(store, event)) : null;
  if (target === old) return;
  const corrected = await correctEvent(store, itemId, m.id, event || null, target, settles);
  if (target) await join(store, target, itemId);
  const before = reservation(store.state, old);
  if (before?.items.includes(itemId) && addedBy(store, old, itemId, m.id)) await removeItem(store, old, itemId);
  return corrected;
}

/**
 * The check-outs waiting for the session's event that the item is still out under: a return or a
 * transfer since drops one.
 */
export function waitingMoves(store: Store): { id: string; itemId: string }[] {
  return waitingIds(store.meta, store.now()).flatMap((id) => {
    const recorded = store.knownEvent(id);
    const it = recorded && item(store.state, recorded.entity_id);
    if (!it) return [];
    const live = isPool(it)
      ? poolLots(it).some((held) => held.lots.some((lot) => lot.id === id))
      : it.status === "out" && it.movement?.id === id;
    return live ? [{ id, itemId: it.id }] : [];
  });
}

/**
 * Answer the session's event (FR-OUT-05): each waiting check-out takes it (`answerMove`), and the
 * session then uses it. Each correction takes its move off the waiting list in the same write, so a
 * retry after a failure corrects none twice. A check-out that joins the list meanwhile takes it too.
 */
export async function answerEvent(store: Store, name: string | undefined) {
  const event = name ? tidyName(name) : "";
  for (;;) {
    const asked = waitingIds(store.meta, store.now());
    if (event)
      for (const { id, itemId } of waitingMoves(store)) {
        await answerMove(store, event, id, itemId);
        await settleWaiting(store, id);
      }
    const left = await setSessionEvent(store, event || undefined, asked);
    if (left.length === 0) return;
  }
}

/** Whether the item joined the reservation's list after the check-out, so only that check-out put it there. */
function addedBy(store: Store, reservationId: string, itemId: string, movementId: string): boolean {
  const checkout = store.knownEvent(movementId);
  if (!checkout) return false;
  return store
    .eventsFor("reservation", reservationId)
    .some((e) => e.type === "item_added" && e.payload.item_id === itemId && replayOrder(e, checkout) > 0);
}

/**
 * The cleaner a movement was recorded under, put right (FR-OUT-50). Appended, the same shape as an
 * event correction: the check-out itself is never rewritten (NFR-DATA-02).
 */
export async function correctCleaner(store: Store, itemId: string, movementId: string, cleaner: string) {
  if (!item(store.state, itemId)) throw new Error("no such item");
  const name = cleaner.trim();
  if (!name) throw new Error("say the corrected name");
  return store.record({
    entity_type: "item",
    entity_id: itemId,
    type: "cleaner_corrected",
    actor_id: actor(store),
    payload: { movement_id: movementId, cleaner: name },
  });
}

/**
 * A stack's share put right (FR-OUT-50): every send-home of lots under the name `was`, whoever holds them,
 * takes `cleaner`. One correction for each send-home, so a share built from several lots is renamed whole.
 */
export async function correctPoolCleaner(store: Store, itemId: string, was: string, cleaner: string) {
  const found = item(store.state, itemId);
  if (!found || !isPool(found)) throw new Error("not a pool");
  const name = cleaner.trim();
  if (!name) throw new Error("say the corrected name");
  const key = cleanerKey(was);
  const targets = new Set<string>();
  for (const held of poolLots(found)) {
    for (const lot of held.lots) {
      if (lot.cleaner && cleanerKey(lot.cleaner) === key) targets.add(lot.cleaning_id ?? lot.id);
    }
  }
  if (targets.size === 0) throw new Error("no one by that name has any of it");
  for (const target of targets) await correctCleaner(store, itemId, target, name);
}

/**
 * Cleaner names used before, most recent first, one per name, case and spacing aside (FR-OUT-48).
 * Every send-home in `log`, a stack's or a single item's, as its last correction now reads it: a name corrected away is
 * not offered again, and a corrected one ranks by the correction's time. Events older than the
 * phone keeps (90 days) have dropped out, so those names age out of the list.
 */
export function usedCleanerNames(log: ReplayEvent[]): string[] {
  const named = new Map<string, { name: string; at: number }>();
  for (const e of [...log].sort(replayOrder)) {
    if ((e.type === "checked_out" || e.type === "cleaning_started") && typeof e.payload.cleaner === "string") {
      named.set(e.id, { name: e.payload.cleaner, at: e.effective_at });
    } else if (e.type === "cleaner_corrected") {
      const target = named.get(e.payload.movement_id as string);
      if (target) named.set(e.payload.movement_id as string, { name: e.payload.cleaner as string, at: e.effective_at });
    }
  }
  const names = new Map<string, string>();
  for (const { name } of [...named.values()].sort((a, b) => b.at - a.at)) {
    if (!names.has(cleanerKey(name))) names.set(cleanerKey(name), tidyName(name));
  }
  return [...names.values()];
}

const USED_CLEANERS = "used cleaner names";

/** The cleaners named before on this device, worked out once per change to the store. */
export const knownCleanerNames = (store: Store) => store.memo(USED_CLEANERS, () => usedCleanerNames(store.known));

/** What a movement is read under now: the event, the reservation it packs, and since when. */
export interface Reading {
  event: string | null;
  reservation_id: string | null;
  /** When it took this reading: the correction's time, or the movement's own. */
  at: number;
}

/**
 * Each corrected movement's reading: its last `event_corrected` in replay order wins, the rule
 * replay uses for the current movement (FR-RES-17).
 */
export function corrections(events: ReplayEvent[]): Map<string, Reading> {
  const last = new Map<string, Reading>();
  for (const e of events.filter((e) => e.type === "event_corrected").sort(replayOrder)) {
    last.set(e.payload.movement_id as string, {
      event: (e.payload.event as string | null | undefined) ?? null,
      reservation_id: (e.payload.reservation_id as string | null | undefined) ?? null,
      at: e.effective_at,
    });
  }
  return last;
}

const CORRECTIONS = "corrections";

/** Every correction this device holds, worked out once per change to the store. */
export const knownCorrections = (store: Store) => store.memo(CORRECTIONS, () => corrections(store.known));

/** A movement's reading: its last correction, else what it recorded. */
export function reading(e: ReplayEvent, corrected: Map<string, Reading>): Reading {
  return (
    corrected.get(e.id) ?? {
      event: (e.payload.event as string | null | undefined) ?? null,
      reservation_id: (e.payload.reservation_id as string | null | undefined) ?? null,
      at: e.effective_at,
    }
  );
}

/**
 * Event names used before, most recent first, one per name, case and spacing aside (FR-RES-27):
 * reservations not cancelled, the event each item is out under, and each check-out in `log` as it
 * now reads (`corrected`). A corrected name ranks by the correction's time; one corrected away is
 * not offered again.
 */
export function usedEventNames(state: State, log: ReplayEvent[], corrected: Map<string, Reading>): string[] {
  const named: [string, number][] = [];
  const add = (name: unknown, at: unknown) => {
    if (typeof name === "string" && name.trim()) named.push([tidyName(name), typeof at === "number" ? at : 0]);
  };
  for (const r of Object.values(state.reservation ?? {})) {
    if (!r.cancelled) add(r.event, r.modified_at ?? r.added_at);
  }
  for (const it of Object.values(state.item ?? {})) {
    const m = it.movement as Movement | null | undefined;
    if (m) add(m.event, corrected.get(m.id)?.at ?? m.at);
  }
  for (const e of log) {
    if (e.type !== "checked_out") continue;
    const r = reading(e, corrected);
    add(r.event, r.at);
  }
  const names = new Map<string, string>();
  for (const [name] of named.sort((a, b) => b[1] - a[1])) {
    if (!names.has(eventNameKey(name))) names.set(eventNameKey(name), name);
  }
  return [...names.values()];
}

const USED_NAMES = "used event names";

/** The names used before on this device (FR-RES-27), worked out once per change to the store. */
export const knownEventNames = (store: Store) =>
  store.memo(USED_NAMES, () => usedEventNames(store.state, store.known, knownCorrections(store)));

export interface HistoryEntry {
  id: string;
  type:
    | "checked_out"
    | "checked_in"
    | "recounted"
    | "pool_missing"
    | "pool_found"
    | "pool_written_off"
    | "cleaning_ended"
    | "cleaning_started";
  actor_id: string;
  holder_id: string | null;
  event: string | null;
  supersedes: string | null;
  at: number;
  notes: Note[];
  /** Set on a pool's line (FR-INV-34, FR-INV-35): how many this checked-out or checked-in carried, or a recount's new count. */
  count?: number;
  /** Set only on a "recounted" or "pool_written_off" line (FR-INV-35, FR-INV-49): why. */
  reason?: string | null;
  /** Set when the gear went home with someone (FR-OUT-46), as its last correction reads. */
  cleaner?: string;
}

/**
 * The item's movements, newest first, each with its notes (FR-INV-09). A merged
 * duplicate's movements belong to the survivor (FR-INV-13). A pool's recounts
 * and missing counts are here too, alongside its checked-out and checked-in lines (FR-INV-35).
 */
export function history(log: Log, itemId: string): HistoryEntry[] {
  const notes = aliases(log.state, itemId).flatMap((id) => (item(log.state, id)?.notes ?? []) as Note[]);
  const events = aliases(log.state, itemId)
    .flatMap((id) => log.eventsFor("item", id))
    .sort(replayOrder);
  // The last correction wins, the same rule replay uses for the current movement (FR-RES-17).
  const corrected = corrections(events);
  const renamed = new Map<string, string>();
  for (const e of events) {
    if (e.type === "cleaner_corrected") renamed.set(e.payload.movement_id as string, e.payload.cleaner as string);
  }
  return events
    .filter(
      (e) =>
        e.type === "checked_out" ||
        e.type === "checked_in" ||
        e.type === "recounted" ||
        e.type === "pool_missing" ||
        e.type === "pool_found" ||
        e.type === "pool_written_off" ||
        e.type === "cleaning_ended" ||
        e.type === "cleaning_started",
    )
    .map((e) => ({
      id: e.id,
      type: e.type as HistoryEntry["type"],
      actor_id: e.actor_id,
      holder_id: (e.payload.holder_id as string | undefined) ?? null,
      event: reading(e, corrected).event,
      supersedes: (e.payload.supersedes as string | undefined) ?? null,
      at: e.effective_at,
      notes: notes.filter((n) => n.movement_id === e.id),
      count: (e.payload.count as number | undefined) ?? undefined,
      reason: (e.payload.reason as string | undefined) ?? null,
      cleaner: renamed.get(e.id) ?? (e.payload.cleaner as string | undefined),
    }))
    .reverse();
}
