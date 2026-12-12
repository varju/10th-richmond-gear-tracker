import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { IDBFactory } from "fake-indexeddb";
import { beforeEach, describe, expect, test } from "vitest";
import * as act from "./actions";
import type { ServerEvent } from "./api";
import { hasOpenConflict, openConflicts, reviewConflict } from "./conflicts";
import { openDb } from "./db";
import * as mv from "./movement";
import type { State } from "./replay";
import {
  type Conflict,
  conflicts,
  type NearbyNote,
  nearby,
  overStock,
  type ReservationInput,
  reservation,
  type Shortfall,
} from "./reservations";
import { Store } from "./store";

// Two devices, offline, both check out one tent (FR-OFF-10). Replay queues it; this decides when it is settled.
let store: Store;
let clock = 1_000;
let tent: string;

beforeEach(async () => {
  clock = 1_000;
  store = await Store.open(await openDb("test", new IDBFactory()), () => clock++);
  await store.setMeta({ user: { id: "alice", name: "Alice", role: "user", active: true } });
  tent = await act.createItem(store, { name: "Tent" });
});

function checkout(id: string, device: string, seq: number, holder: string, at: number, event?: string): ServerEvent {
  return {
    id,
    entity_type: "item",
    entity_id: tent,
    type: "checked_out",
    actor_id: holder,
    device_id: device,
    device_seq: seq,
    occurred_at: at,
    clock_offset: 0,
    effective_at: at,
    received_at: at,
    seq,
    payload: { holder_id: holder, event: event ?? null },
  };
}

const bob = () => checkout("01000000000000000000000001", "phone-a", 1, "bob", 5_000, "Spring camp");
const carol = () => checkout("01000000000000000000000002", "phone-b", 1, "carol", 6_000);

test("two check-outs from different devices with no check-in between is open, later one first", async () => {
  await store.receive([carol(), bob()], 2);
  const open = openConflicts(store.state);
  expect(open).toHaveLength(1);
  expect(open[0]!.item.id).toBe(tent);
  expect(open[0]!.earlier.holder_id).toBe("bob");
  expect(open[0]!.later.holder_id).toBe("carol");
  expect(hasOpenConflict(store.state, tent)).toBe(true);
});

test("a check-in after the conflict closes it", async () => {
  await store.receive([bob(), carol()], 2);
  clock = 10_000; // after both check-outs, or replay would put the check-in first
  await mv.checkIn(store, tent);
  expect(openConflicts(store.state)).toEqual([]);
  expect(hasOpenConflict(store.state, tent)).toBe(false);
});

test("sending the item home does not close the conflict (FR-OFF-10, FR-OUT-46)", async () => {
  await store.receive([bob(), carol()], 2);
  clock = 10_000;
  await mv.sendItemHome(store, tent, { cleaner: "Smith" });
  expect(openConflicts(store.state).map((c) => c.later.holder_id)).toEqual(["carol"]);
  expect(openConflicts(store.state)[0]!.item.movement?.cleaner).toBe("Smith");
});

test("a transfer after the conflict closes it; a transfer is never a conflict itself (FR-OUT-12)", async () => {
  await store.receive([bob(), carol()], 2);
  clock = 10_000;
  await mv.transfer(store, tent);
  expect(openConflicts(store.state)).toEqual([]);
});

test("reviewing keeps the later holder and records one field change, then it is closed", async () => {
  await store.receive([bob(), carol()], 2);
  await reviewConflict(store, tent);
  expect(store.pending.at(-1)).toMatchObject({
    entity_type: "item",
    type: "field_changed",
    payload: { field: "reviewed_movement", value: "01000000000000000000000002", old: null },
  });
  expect(openConflicts(store.state)).toEqual([]);
  expect(store.state.item![tent]!.holder_id).toBe("carol");
  await expect(reviewConflict(store, tent)).rejects.toThrow("no open conflict");
});

test("a reviewed conflict reopens if the same two devices clash again", async () => {
  await store.receive([bob(), carol()], 2);
  await reviewConflict(store, tent);
  // Both devices check out again without a check-in: the earlier one is carol's, the later is a new one.
  await store.receive([checkout("01000000000000000000000003", "phone-a", 2, "bob", 7_000)], 3);
  const open = openConflicts(store.state);
  expect(open).toHaveLength(1);
  expect(open[0]!.later.id).toBe("01000000000000000000000003");
});

test("nothing open on an item with no conflicts, or none at all", () => {
  expect(openConflicts(store.state)).toEqual([]);
  expect(hasOpenConflict(store.state, tent)).toBe(false);
});

// --- reservation clashes, shared with the server ----------------------------------------

/** The vectors gear_tracker/conflicts.py runs (FR-MCP-06). Both sides must give the same answer. */
interface ClashVector {
  name: string;
  state: State;
  draft?: ReservationInput;
  draft_from?: string;
  as_read?: Pick<ReservationInput, "items" | "generics">;
  nearby?: Record<string, NearbyNote[]>;
  exclude?: string;
  saved?: ReservationInput;
  conflicts: Conflict[];
  over_stock?: Shortfall[];
}

const dir = join(import.meta.dirname, "../../../vectors/reservations/");
const vectors = readdirSync(dir)
  .filter((f) => f.endsWith(".json"))
  .map((f) => [f, JSON.parse(readFileSync(dir + f, "utf8")) as ClashVector] as const);

const draftOf = (v: ClashVector): ReservationInput => v.draft ?? reservation(v.state, v.draft_from!)!;

describe("shared reservation vectors", () => {
  test.each(vectors)("%s", (_file, vector) => {
    expect(conflicts(vector.state, draftOf(vector), vector.exclude)).toStrictEqual(vector.conflicts);
  });

  test.each(vectors)("%s: short only where the draft alone is", (_file, vector) => {
    expect(overStock(vector.state, draftOf(vector), vector.saved)).toStrictEqual(vector.over_stock ?? []);
  });

  test.each(vectors.filter(([, v]) => v.as_read))("%s: as read", (_file, vector) => {
    const { items, generics } = draftOf(vector);
    expect({ items, generics }).toStrictEqual(vector.as_read);
  });

  test.each(vectors.filter(([, v]) => v.nearby))("%s: nearby", (_file, vector) => {
    expect(nearby(vector.state, draftOf(vector), vector.exclude)).toStrictEqual(vector.nearby);
  });

  test("there are vectors to run", () => {
    expect(vectors.length).toBeGreaterThan(5);
  });
});
