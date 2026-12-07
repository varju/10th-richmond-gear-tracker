import { IDBFactory } from "fake-indexeddb";
import { beforeEach, expect, test } from "vitest";
import * as act from "./actions";
import { openDb } from "./db";
import * as inv from "./inventory";
import { checkIn, checkOut } from "./movement";
import { addNote } from "./notes";
import { createReservation } from "./reservations";
import { raiseTicket } from "./repairs";
import * as mv from "./movement";
import { Store } from "./store";

let store: Store;
let clock = 1_000;

beforeEach(async () => {
  clock = 1_000;
  store = await Store.open(await openDb("test", new IDBFactory()), () => clock++);
  await store.setMeta({ user: { id: "alice", name: "Alice", role: "admin", active: true } });
});

async function fixture() {
  const cold = await act.createLocation(store, "Cold locker");
  const warm = await act.createLocation(store, "Warm locker");
  const t1 = await act.createItem(store, { name: "Tent 1", home_location_id: cold, sub_location: "shelf 4" });
  const t2 = await act.createItem(store, { name: "Tent 2", home_location_id: cold, sub_location: "shelf 4" });
  const stove = await act.createItem(store, { name: "Stove", home_location_id: warm, sub_location: "" });
  return { cold, warm, t1, t2, stove };
}

/** A generic with three units, one of them nicknamed, plus the single items above. */
async function withUnits() {
  const f = await fixture();
  const tents = await act.createGeneric(store, { name: "4-person tent", home_location_id: f.cold });
  const u1 = await act.addUnit(store, tents);
  const u2 = await act.addUnit(store, tents);
  const u3 = await act.createUnit(store, { parent_id: tents, number: "7", nickname: "patched fly" });
  return { ...f, tents, u1, u2, u3 };
}

const TODAY = "1970-01-01";

const names = (filter: inv.Filter) => inv.search(store.state, filter).map((i) => inv.displayName(store.state, i));

test("isPool and poolCounts read a pool's counts, a holder back at zero left out (FR-INV-34, FR-INV-36)", () => {
  const bowls: inv.Item = {
    id: "bowls",
    name: "Bowls",
    generic: true,
    pool: true,
    pool_in: 4,
    pool_out: { bob: 3, carol: 0 },
  };
  expect(inv.isPool(bowls)).toBe(true);
  expect(inv.poolCounts(bowls)).toEqual({
    owned: 7,
    in: 4,
    missing: 0,
    out: [{ holder_id: "bob", count: 3 }],
  });
  expect(inv.isPool({ id: "tent-1", name: "Tent" })).toBe(false);
  expect(inv.poolCounts({ id: "bowls", pool_in: 10 })).toEqual({ owned: 10, in: 10, missing: 0, out: [] });
  expect(inv.poolCounts({ ...bowls, pool_missing: 2 })).toEqual({
    owned: 9,
    in: 4,
    missing: 2,
    out: [{ holder_id: "bob", count: 3 }],
  });
});

test("returnFrom takes the oldest of the rest first, a count no lot explains before any lot (FR-OUT-59)", () => {
  const lot = (id: string, count: number, at: number, reservation_id: string | null) => ({
    id,
    count,
    event: null,
    reservation_id,
    at,
  });
  const bowls: inv.Item = {
    id: "bowls",
    name: "Bowls",
    generic: true,
    pool: true,
    pool_in: 15,
    pool_out: { bob: 3, carol: 2 },
    pool_lots: { bob: [lot("b1", 1, 200, "r1")], carol: [lot("c1", 2, 100, null)] },
  };
  expect(inv.returnFrom(store.state, bowls, "alice", 4)).toEqual([
    { holder_id: "bob", count: 2 },
    { holder_id: "carol", count: 2 },
  ]);
  expect(inv.returnFrom(store.state, bowls, "alice", 1, ["r1"])).toEqual([{ holder_id: "bob", count: 1 }]);
});

test("search matches every word against the name, not the home (FR-INV-07)", async () => {
  const f = await fixture();
  expect(names({})).toEqual(["Stove", "Tent 1", "Tent 2"]);
  expect(names({ query: "tent 2" })).toEqual(["Tent 2"]);
  expect(names({ query: "shelf" })).toEqual([]);
  expect(names({ location_id: f.warm })).toEqual(["Stove"]);
  expect(names({ sub_location: "shelf 4", status: "in" })).toEqual(["Tent 1", "Tent 2"]);
});

test("search also matches the description, a unit's generic's too, and lists name matches first (FR-INV-79, FR-INV-80, FR-INV-81)", async () => {
  const f = await withUnits();
  await act.updateItem(store, f.stove, { description: "Spare tent poles in the blue bag" });
  await act.updateItem(store, f.tents, { description: "Blue fly" });
  expect(names({ query: "tent" })).toEqual([
    "4-person tent #1",
    "4-person tent #2",
    "4-person tent #7 (patched fly)",
    "Tent 1",
    "Tent 2",
    "Stove",
  ]);
  expect(names({ query: "blue" })).toEqual([
    "4-person tent #1",
    "4-person tent #2",
    "4-person tent #7 (patched fly)",
    "Stove",
  ]);
  expect(names({ query: "patched blue" })).toEqual(["4-person tent #7 (patched fly)"]);
  expect(names({ query: "poles tent" })).toEqual(["Stove"]);
  expect(inv.rows(store.state, { query: "tent" }).map((r) => r.name)).toEqual([
    "4-person tent",
    "Tent 1",
    "Tent 2",
    "Stove",
  ]);
});

test("a unit is named by its generic, its number and its nickname (FR-INV-22)", async () => {
  const f = await withUnits();
  const name = (id: string) => inv.displayName(store.state, inv.item(store.state, id)!);
  expect(name(f.u1)).toBe("4-person tent #1");
  expect(name(f.u3)).toBe("4-person tent #7 (patched fly)");
  expect(inv.displayName(store.state, inv.item(store.state, f.tents)!)).toBe("4-person tent");
  // A unit starts at its generic's home (FR-INV-29).
  expect(inv.item(store.state, f.u1)?.home_location_id).toBe(f.cold);
  // The generic itself never moves, so it has no status.
  expect(inv.item(store.state, f.tents)?.status).toBeUndefined();
});

test("the number offered follows the largest one in use, and is unique under the parent (FR-INV-23)", async () => {
  const f = await withUnits();
  expect(inv.nextNumber(store.state, f.tents)).toBe("8");
  expect(inv.numberTaken(store.state, f.tents, "7")).toBe(true);
  expect(inv.numberTaken(store.state, f.tents, "7", f.u3)).toBe(false);
  await expect(act.createUnit(store, { parent_id: f.tents, number: " 7 " })).rejects.toThrow("#7 is taken");
  await expect(act.createUnit(store, { parent_id: f.t1, number: "1" })).rejects.toThrow("not a generic item");
  await expect(act.createUnit(store, { parent_id: f.tents, number: "  " })).rejects.toThrow("a unit needs a number");
});

test("a number is what is written on the gear, and units sort numbers first (FR-INV-23)", async () => {
  const f = await withUnits();
  const lettered = await act.createUnit(store, { parent_id: f.tents, number: " 3b " });
  await act.createUnit(store, { parent_id: f.tents, number: "10" });
  expect(inv.item(store.state, lettered)?.number).toBe("3b");
  expect(inv.displayName(store.state, inv.item(store.state, lettered)!)).toBe("4-person tent #3b");
  // Whole numbers in numeric order, so 7 comes before 10; the rest as text, after.
  expect(inv.unitsOf(store.state, f.tents).map((u) => u.number)).toEqual(["1", "2", "7", "10", "3b"]);
  // A letter in use is still offered a whole number.
  expect(inv.nextNumber(store.state, f.tents)).toBe("11");
});

test("a unit is searched by its generic's name, its nickname and its number", async () => {
  const f = await withUnits();
  expect(names({ query: "4-person" })).toEqual([
    "4-person tent #1",
    "4-person tent #2",
    "4-person tent #7 (patched fly)",
  ]);
  expect(names({ query: "patched" })).toEqual(["4-person tent #7 (patched fly)"]);
  expect(names({ query: "#2" })).toEqual(["4-person tent #2"]);
  // The generic is not a row in search; it is a row in the list.
  expect(names({}).includes("4-person tent")).toBe(false);
  expect(f.u2).toBeTruthy();
});

test("the list is one row per generic with counts, single items on their own (FR-INV-25)", async () => {
  const f = await withUnits();
  await checkOut(store, f.u1, { event: "Fall Camp" });
  const list = inv.rows(store.state, {});
  expect(list.map((r) => [r.kind, r.name])).toEqual([
    ["generic", "4-person tent"],
    ["single", "Stove"],
    ["single", "Tent 1"],
    ["single", "Tent 2"],
  ]);
  const tents = list[0] as inv.GenericRow;
  expect(tents.counts).toEqual({ in: 2, out: 1, missing: 0 });
  expect(tents.units.map((u) => u.number)).toEqual(["1", "2", "7"]);
  expect(inv.countItems(list)).toBe(6);
});

test("a missing unit counts as neither in nor out", async () => {
  const f = await withUnits();
  await checkOut(store, f.u1, { event: "Fall Camp" });
  await act.markMissing(store, f.u2);
  await checkOut(store, f.u3, { event: "Fall Camp" });
  await act.markMissing(store, f.u3);
  const tents = inv.rows(store.state, {})[0] as inv.GenericRow;
  expect(tents.counts).toEqual({ in: 0, out: 1, missing: 2 });
});

test("a unit in, a unit out and a unit missing each count once", async () => {
  const f = await withUnits();
  await checkOut(store, f.u1, { event: "Fall Camp" });
  await act.markMissing(store, f.u2);
  const tents = inv.rows(store.state, {})[0] as inv.GenericRow;
  expect(tents.counts).toEqual({ in: 1, out: 1, missing: 1 });
});

test("a status filter narrows a generic's units but not its counts", async () => {
  const f = await withUnits();
  await checkOut(store, f.u1, { event: "Fall Camp" });
  const tents = inv.rows(store.state, { status: "in" })[0] as inv.GenericRow;
  expect(tents.units).toHaveLength(2);
  expect(tents.counts).toEqual({ in: 2, out: 1, missing: 0 });
});

test("a pool is its own row, with in and out counts instead of units (FR-INV-36)", async () => {
  const f = await fixture();
  const bowls = await act.createPool(store, { name: "Bowls" }, 20);
  await mv.checkOutPool(store, bowls, { count: 6 });
  const list = inv.rows(store.state, {});
  expect(list.map((r) => [r.kind, r.name])).toEqual([
    ["pool", "Bowls"],
    ["single", "Stove"],
    ["single", "Tent 1"],
    ["single", "Tent 2"],
  ]);
  const row = list[0] as inv.PoolRow;
  expect(row.pool).toEqual({ owned: 20, in: 14, missing: 0, out: [{ holder_id: "alice", count: 6 }] });
  // A pool's own quantity counts as that many things, not one generic row.
  expect(inv.countItems(list)).toBe(23);
  expect(f.stove).toBeTruthy();
});

test("a pool matches a location filter on its home and a status filter on its counts (FR-INV-36)", async () => {
  const f = await fixture();
  const bowls = await act.createPool(store, { name: "Bowls", home_location_id: f.cold }, 20);
  const names = (filter: inv.Filter) => inv.rows(store.state, filter).map((r) => r.name);
  expect(names({ location_id: f.cold })).toContain("Bowls");
  expect(names({ status: "in" })).toContain("Bowls");
  expect(names({ status: "out" })).not.toContain("Bowls");
  await mv.checkOutPool(store, bowls, { count: 20 });
  expect(names({ status: "out" })).toContain("Bowls");
  expect(names({ status: "in" })).not.toContain("Bowls");
  expect(names({ status: "missing" })).not.toContain("Bowls");
  await mv.markPoolMissing(store, bowls, { count: 1 });
  expect(names({ status: "missing" })).toContain("Bowls");
  expect(names({ status: "out" })).toContain("Bowls");
  await mv.markPoolFound(store, bowls, 1);
  expect(names({ status: "missing" })).not.toContain("Bowls");
});

test("filters apply to units, and show the generics that have any (FR-INV-25)", async () => {
  const f = await withUnits();
  await checkOut(store, f.u1, { event: "Fall Camp" });
  const out = inv.rows(store.state, { status: "out" });
  expect(out.map((r) => r.name)).toEqual(["4-person tent"]);
  expect((out[0] as inv.GenericRow).units.map((u) => u.id)).toEqual([f.u1]);
  // #7 was made without a home, so a location filter drops it from the row.
  const cold = inv.rows(store.state, { location_id: f.cold });
  expect((cold[0] as inv.GenericRow).units).toHaveLength(2);
  // Searching the generic's name finds the row even with no units under it.
  const empty = await act.createGeneric(store, { name: "Dutch oven" });
  expect(inv.rows(store.state, { query: "dutch" }).map((r) => r.name)).toEqual(["Dutch oven"]);
  expect(empty).toBeTruthy();
});

test("marking an item generic keeps it, under the number given (FR-INV-26)", async () => {
  const f = await fixture();
  await act.bindCode(store, "ABCDEFGH23", f.t1);
  await checkOut(store, f.t1, { event: "Fall Camp" });
  const genericId = await act.makeGeneric(store, f.t1);

  const generic = inv.item(store.state, genericId)!;
  const unit = inv.item(store.state, f.t1)!;
  expect(generic).toMatchObject({ name: "Tent 1", generic: true, home_location_id: f.cold });
  expect(unit).toMatchObject({ parent_id: genericId, number: "1", name: null, status: "out" });
  expect(inv.displayName(store.state, unit)).toBe("Tent 1 #1");
  // The sticker and the movement stay where they were.
  expect(inv.currentCode(store.state, f.t1)?.id).toBe("ABCDEFGH23");
  expect(unit.movement?.event).toBe("Fall Camp");
  await expect(act.makeGeneric(store, f.t1)).rejects.toThrow("already one of several");

  // The number is the person's to pick: what is painted on the gear (FR-INV-23).
  const lettered = await act.makeGeneric(store, f.t2, " B ");
  expect(inv.displayName(store.state, inv.item(store.state, f.t2)!)).toBe("Tent 2 #B");
  expect(lettered).toBeTruthy();
  await expect(act.makeGeneric(store, f.stove, " ")).rejects.toThrow("a unit needs a number");
});

test("marking an item generic keeps its categories, on the generic its unit reads them from (FR-INV-26, FR-SET-07)", async () => {
  const f = await fixture();
  const kitchen = await act.createCategory(store, "Camp kitchen");
  await act.updateItem(store, f.stove, { category_ids: [kitchen] });
  const genericId = await act.makeGeneric(store, f.stove);

  expect(inv.categoriesOf(store.state, inv.item(store.state, genericId)!)).toEqual([kitchen]);
  expect(inv.categoriesOf(store.state, inv.item(store.state, f.stove)!)).toEqual([kitchen]);
});

test("a single item becomes a counted stack, the way it becomes a generic (FR-INV-26, FR-INV-34)", async () => {
  const f = await fixture();
  await act.bindCode(store, "ABCDEFGH23", f.stove);
  await checkOut(store, f.stove, { event: "Fall Camp" });
  await checkIn(store, f.stove);
  const poolId = await act.makePool(store, f.stove, 20);

  const pool = inv.item(store.state, poolId)!;
  expect(pool).toMatchObject({ name: "Stove", generic: true, pool: true, pool_in: 20, pool_out: {} });
  expect(inv.poolCounts(pool)).toEqual({ owned: 20, in: 20, missing: 0, out: [] });
  // The original record folds into the pool, like a duplicate: its sticker and history stay reachable.
  expect(inv.item(store.state, f.stove)?.merged_into).toBe(poolId);
  expect(inv.currentCode(store.state, poolId)?.id).toBe("ABCDEFGH23");
  expect(inv.aliases(store.state, poolId)).toContain(f.stove);

  await expect(act.makePool(store, f.t1, 0)).rejects.toThrow("quantity");
  await checkOut(store, f.t1, { event: "Fall Camp" });
  await expect(act.makePool(store, f.t1, 1)).rejects.toThrow("return it first");
  await expect(act.makePool(store, poolId, 1)).rejects.toThrow("already several");
});

test("a generic with one unit becomes a single item again, the reverse of makeGeneric (FR-INV-33)", async () => {
  const f = await fixture();
  const category = await act.createCategory(store, "Tents");
  const tents = await act.createGeneric(store, {
    name: "4-person tent, Brand X",
    description: "green, two poles",
    home_location_id: f.cold,
    sub_location: "shelf 2",
    category_ids: [category],
    purchase_date: "2024-03-01",
  });
  const u1 = await act.createUnit(store, { parent_id: tents, number: "1", nickname: "patched fly" });
  await act.bindCode(store, "ABCDEFGH23", u1);
  await checkOut(store, u1, { event: "Fall Camp" });
  await checkIn(store, u1);
  const movement = inv.item(store.state, u1)!.movement;

  const unitId = await act.makeSingle(store, tents);
  expect(unitId).toBe(u1);

  const single = inv.item(store.state, u1)!;
  expect(single).toMatchObject({
    name: "4-person tent, Brand X",
    description: "green, two poles · patched fly",
    parent_id: null,
    number: null,
    nickname: null,
    home_location_id: f.cold,
    sub_location: "shelf 2",
    purchase_date: "2024-03-01",
    category_ids: [category],
    status: "in",
  });
  expect(inv.displayName(store.state, single)).toBe("4-person tent, Brand X");
  // The code and the history stay where they were, same as makeGeneric's forward direction.
  expect(inv.currentCode(store.state, u1)?.id).toBe("ABCDEFGH23");
  expect(single.movement).toEqual(movement);
  // The generic is folded into the unit, like a duplicate record (FR-INV-13).
  expect(inv.item(store.state, tents)?.merged_into).toBe(u1);
  expect(inv.rows(store.state, {}).map((r) => r.name)).toEqual(["4-person tent, Brand X", "Stove", "Tent 1", "Tent 2"]);
});

test("makeSingle keeps the unit's own home over the generic's default (FR-INV-29)", async () => {
  const f = await fixture();
  const tents = await act.createGeneric(store, { name: "Tent", home_location_id: f.cold, sub_location: "shelf 1" });
  const u1 = await act.createUnit(store, {
    parent_id: tents,
    number: "1",
    home_location_id: f.warm,
    sub_location: "shelf 9",
  });
  await act.makeSingle(store, tents);
  expect(inv.item(store.state, u1)).toMatchObject({ home_location_id: f.warm, sub_location: "shelf 9" });
});

test("makeSingle needs a generic, unmerged, with no more than one unit that is in (FR-INV-33, FR-INV-39)", async () => {
  const f = await withUnits();
  await expect(act.makeSingle(store, f.t1)).rejects.toThrow("not a generic item");
  await expect(act.makeSingle(store, f.tents)).rejects.toThrow("needs no more than one unit");

  await act.deleteItem(store, f.u2);
  await act.deleteItem(store, f.u3);
  await checkOut(store, f.u1, { event: "Fall Camp" });
  await expect(act.makeSingle(store, f.tents)).rejects.toThrow("return it first");
  await checkIn(store, f.u1);

  const unitId = await act.makeSingle(store, f.tents);
  expect(unitId).toBe(f.u1);
  await expect(act.makeSingle(store, f.tents)).rejects.toThrow("already merged");
});

test("a generic with no units becomes a fresh single item, the reverse of makeGeneric with nothing to fall back on (FR-INV-39)", async () => {
  const category = await act.createCategory(store, "Tents");
  const tents = await act.createGeneric(store, {
    name: "4-person tent, Brand X",
    description: "green, two poles",
    category_ids: [category],
    purchase_date: "2024-03-01",
  });

  const newId = await act.makeSingle(store, tents);

  const single = inv.item(store.state, newId)!;
  expect(single).toMatchObject({
    name: "4-person tent, Brand X",
    description: "green, two poles",
    category_ids: [category],
    purchase_date: "2024-03-01",
    status: "in",
  });
  expect(single.parent_id).toBeFalsy();
  expect(single.generic).toBeFalsy();
  // The generic is folded into the new item, like a duplicate record (FR-INV-13).
  expect(inv.item(store.state, tents)?.merged_into).toBe(newId);
});

test("a generic with no units becomes a counted pool (FR-INV-40)", async () => {
  const f = await fixture();
  const category = await act.createCategory(store, "Tents");
  const tents = await act.createGeneric(store, {
    name: "4-person tent, Brand X",
    home_location_id: f.cold,
    category_ids: [category],
  });

  const poolId = await act.makePool(store, tents, 6);

  const pool = inv.item(store.state, poolId)!;
  expect(pool).toMatchObject({ name: "4-person tent, Brand X", generic: true, pool: true, pool_in: 6, pool_out: {} });
  expect(inv.item(store.state, tents)?.merged_into).toBe(poolId);
});

test("a generic whose units are all unused becomes a counted pool, its units folded in (FR-INV-40)", async () => {
  const kettle = await act.createGeneric(store, { name: "Kettle" });
  const units = await act.addUnits(store, kettle, 3);
  expect(inv.poolBlockers(store.state, kettle, TODAY)).toEqual([]);

  const poolId = await act.makePool(store, kettle, 3);

  expect(inv.item(store.state, poolId)).toMatchObject({ pool: true, pool_in: 3 });
  for (const id of [...units, kettle]) expect(inv.item(store.state, id)?.merged_into).toBe(poolId);
  expect(inv.unitsOf(store.state, kettle)).toEqual([]);
});

test("a used unit stops a counted pool and says why (FR-INV-40, FR-INV-86)", async () => {
  const generic = await act.createGeneric(store, { name: "Fly" });
  const [u1, u2, u3, u4, u5, u6, u7] = (await act.addUnits(store, generic, 7)) as [
    string,
    string,
    string,
    string,
    string,
    string,
    string,
  ];
  await act.bindCode(store, "ABCDEFGH23", u1);
  await checkOut(store, u2);
  await checkOut(store, u3);
  await checkIn(store, u3);
  await act.updateUnit(store, u4, { nickname: "patched" });
  await raiseTicket(store, u5, "torn fly");
  await addNote(store, { entity_type: "item", entity_id: u6 }, "smells");
  await act.markMissing(store, u7);

  const blockers = inv.poolBlockers(store.state, generic, TODAY);
  expect(blockers).toEqual([
    "#1 has a code",
    "#2 is out",
    "#3 has history",
    "#4 has history",
    "#5 has a repair ticket",
    "#6 has notes",
    "#7 is missing",
  ]);
  expect(inv.describeBlockers(blockers)).toBe("#1 has a code, #2 is out, #3 has history, and 4 more");
  await expect(act.makePool(store, generic, 7)).rejects.toThrow("every unit must be unused: #1 has a code");
});

test("a unit on an event or retired stops a counted pool (FR-INV-40)", async () => {
  const generic = await act.createGeneric(store, { name: "Fly" });
  const [u1, u2] = (await act.addUnits(store, generic, 2)) as [string, string];
  await createReservation(store, {
    event: "Fall Camp",
    starts: "2026-10-02",
    ends: "2026-10-04",
    items: [u1],
    generics: [],
  });
  await act.retireItem(store, u2);

  expect(inv.poolBlockers(store.state, generic, TODAY)).toEqual(["#1 is on an event", "#2 is retired"]);
});

test("grouping two singles makes a generic from the picked item's name (FR-INV-30)", async () => {
  const f = await fixture();
  await act.bindCode(store, "ABCDEFGH23", f.t1);
  await checkOut(store, f.t1, { event: "Fall Camp" });
  const genericId = await act.groupWith(store, f.t1, f.t2, { mine: "2", other: "1" });

  expect(inv.item(store.state, genericId)).toMatchObject({ name: "Tent 2", generic: true });
  expect(inv.displayName(store.state, inv.item(store.state, f.t2)!)).toBe("Tent 2 #1");
  expect(inv.displayName(store.state, inv.item(store.state, f.t1)!)).toBe("Tent 2 #2");
  // Both stay: neither points at the other, and each keeps its own home and history.
  expect(inv.item(store.state, f.t1)?.merged_into).toBeUndefined();
  expect(inv.item(store.state, f.t1)?.home_location_id).toBe(f.cold);
  expect(inv.currentCode(store.state, f.t1)?.id).toBe("ABCDEFGH23");
  expect(inv.item(store.state, f.t1)?.movement?.event).toBe("Fall Camp");
});

test("grouping with a generic, or one of its units, joins the one already there (FR-INV-30)", async () => {
  const f = await withUnits();
  await act.groupWith(store, f.t1, f.tents, { mine: "8" });
  expect(inv.displayName(store.state, inv.item(store.state, f.t1)!)).toBe("4-person tent #8");

  // A unit stands for its generic: joining it joins the generic.
  await act.groupWith(store, f.t2, f.u1, { mine: "9" });
  expect(inv.displayName(store.state, inv.item(store.state, f.t2)!)).toBe("4-person tent #9");
  expect(inv.generics(store.state)).toHaveLength(1);
});

test("a group is refused before anything is written (FR-INV-30)", async () => {
  const f = await withUnits();
  await expect(act.groupWith(store, f.t1, f.t1, { mine: "2" })).rejects.toThrow("cannot be grouped with itself");
  await expect(act.groupWith(store, f.t1, f.t2, { mine: "1", other: "1" })).rejects.toThrow(
    "the two need different numbers",
  );
  await expect(act.groupWith(store, f.t1, f.tents, { mine: "1" })).rejects.toThrow("#1 is taken");
  await expect(act.groupWith(store, f.t1, f.tents, { mine: " " })).rejects.toThrow("a unit needs a number");
  await expect(act.groupWith(store, f.u1, f.t1, { mine: "1" })).rejects.toThrow("already one of several");
  // Nothing above got as far as a write.
  expect(inv.generics(store.state).map((g) => g.id)).toEqual([f.tents]);
  expect(inv.item(store.state, f.t1)?.parent_id).toBeUndefined();
});

test("a generic retires only when every unit has (FR-INV-27)", async () => {
  const f = await withUnits();
  await expect(act.retireItem(store, f.tents)).rejects.toThrow("retire its units first");
  for (const id of [f.u1, f.u2, f.u3]) await act.retireItem(store, id);
  await act.retireItem(store, f.tents);
  expect(inv.item(store.state, f.tents)?.retired).toBe(true);
});

test("a unit moves to another generic, and a taken number is bumped (FR-INV-28)", async () => {
  const f = await withUnits();
  const other = await act.createGeneric(store, { name: "3-person tent" });
  await act.createUnit(store, { parent_id: other, number: "1" });
  await act.moveUnit(store, f.u1, other);
  expect(inv.item(store.state, f.u1)).toMatchObject({ parent_id: other, number: "2" });
  expect(inv.unitsOf(store.state, f.tents).map((u) => u.id)).toEqual([f.u2, f.u3]);
  await expect(act.moveUnit(store, f.t1, other)).rejects.toThrow("not a unit");
});

test("moving or grouping refuses a pool or a retired generic", async () => {
  const f = await withUnits();
  const pool = await act.createPool(store, { name: "Tent pegs" }, 40);
  await expect(act.moveUnit(store, f.u1, pool)).rejects.toThrow("a pool has no units");
  await expect(act.groupWith(store, f.t1, pool, { mine: "1" })).rejects.toThrow("a pool has no units");

  for (const id of [f.u1, f.u2, f.u3]) await act.retireItem(store, id);
  await act.retireItem(store, f.tents);
  await act.unretireItem(store, f.u2);
  await expect(act.groupWith(store, f.t1, f.u2, { mine: "8" })).rejects.toThrow("generic is retired");
  const other = await act.createGeneric(store, { name: "3-person tent" });
  await act.createUnit(store, { parent_id: other, number: "1" });
  const unit = inv.unitsOf(store.state, other)[0]!.id;
  await expect(act.moveUnit(store, unit, f.tents)).rejects.toThrow("generic is retired");
  await expect(act.addUnit(store, f.tents)).rejects.toThrow("generic is retired");
  await expect(act.addUnit(store, pool)).rejects.toThrow("a pool has no units");
  expect(inv.item(store.state, f.t1)?.parent_id).toBeUndefined();

  const folded = await act.createGeneric(store, { name: "Old name" });
  await act.makeSingle(store, folded);
  await expect(act.moveUnit(store, unit, folded)).rejects.toThrow("that generic is gone");
});

test("retired gear is not moved or grouped", async () => {
  const f = await withUnits();
  await act.retireItem(store, f.u1);
  const other = await act.createGeneric(store, { name: "3-person tent" });
  await expect(act.moveUnit(store, f.u1, other)).rejects.toThrow("it is retired");
  await act.retireItem(store, f.t2);
  await expect(act.groupWith(store, f.t1, f.t2, { mine: "2" })).rejects.toThrow("other item is retired");
  await expect(act.groupWith(store, f.t2, f.t1, { mine: "2" })).rejects.toThrow("it is retired");
});

test("recent generics come back most recently touched first (FR-INV-24)", async () => {
  const f = await withUnits();
  const other = await act.createGeneric(store, { name: "3-person tent" });
  expect(inv.recentGenerics(store.state).map((g) => g.name)).toEqual(["3-person tent", "4-person tent"]);
  await act.addUnit(store, f.tents);
  expect(inv.recentGenerics(store.state).map((g) => g.name)).toEqual(["4-person tent", "3-person tent"]);
  expect(other).toBeTruthy();
});

test("recent generics never offer a pool: it takes no code (FR-INV-24, FR-INV-34)", async () => {
  await act.createPool(store, { name: "Bowls" }, 20);
  const tents = await act.createGeneric(store, { name: "4-person tent" });
  expect(inv.recentGenerics(store.state).map((g) => g.name)).toEqual(["4-person tent"]);
  expect(tents).toBeTruthy();
});

test("search over 500 items stays well inside 200 ms", async () => {
  const cold = await act.createLocation(store, "Cold locker");
  const state = structuredClone(store.state);
  state.item = Object.fromEntries(
    Array.from({ length: 500 }, (_, i) => [
      `i${i}`,
      {
        name: `Item ${i} ${i % 7 === 0 ? "tent" : "tarp"}`,
        home_location_id: cold,
        sub_location: `shelf ${i % 12}`,
        status: "in",
        holder_id: null,
      },
    ]),
  );
  const started = performance.now();
  for (let i = 0; i < 20; i++) inv.search(state, { query: "tent 3" });
  expect((performance.now() - started) / 20).toBeLessThan(200);
});

test("retired items are hidden unless asked for, and come back with their code", async () => {
  const f = await fixture();
  await act.bindCode(store, "ABCDEFGH23", f.t1);
  await act.retireItem(store, f.t1);
  expect(inv.search(store.state, {}).map((i) => i.name)).toEqual(["Stove", "Tent 2"]);
  expect(inv.search(store.state, { retired: true }).map((i) => i.name)).toEqual(["Tent 1"]);
  await act.unretireItem(store, f.t1);
  expect(inv.currentCode(store.state, f.t1)?.id).toBe("ABCDEFGH23");
});

test("the item's current code is the latest binding; older ones still resolve", async () => {
  const f = await fixture();
  await act.bindCode(store, "ABCDEFGH23", f.t1);
  await act.bindCode(store, "BCDEFGHJ34", f.t1);
  expect(inv.codeStatus(store.state, "ABCDEFGH23")).toBe("assigned");
  expect(inv.codeStatus(store.state, "BCDEFGHJ34")).toBe("assigned");
  expect(inv.codeStatus(store.state, "ZZZZZZZZZZ")).toBe("unknown");
  expect(inv.code(store.state, "ABCDEFGH23")?.item_id).toBe(f.t1);
});

test("a released code goes back to unassigned, and can be bound to something else (FR-TAG-14)", async () => {
  const f = await fixture();
  await act.bindCode(store, "ABCDEFGH23", f.t1);
  await store.record({
    entity_type: "code",
    entity_id: "ABCDEFGH23",
    type: "code_released",
    actor_id: "alice",
    payload: {},
  });
  expect(inv.codeStatus(store.state, "ABCDEFGH23")).toBe("unassigned");
  expect(inv.codesFor(store.state, f.t1)).toEqual([]);
  expect(inv.currentCode(store.state, f.t1)).toBeUndefined();

  await act.bindCode(store, "ABCDEFGH23", f.t2);
  expect(inv.codeStatus(store.state, "ABCDEFGH23")).toBe("assigned");
  expect(inv.currentCode(store.state, f.t2)?.id).toBe("ABCDEFGH23");
});

test("updates record only what changed, with the old value", async () => {
  const f = await fixture();
  const before = store.pending.length;
  await act.updateItem(store, f.t1, { name: "Tent 1", sub_location: "shelf 5" });
  const added = store.pending.slice(before);
  expect(added.map((e) => e.payload)).toEqual([{ field: "sub_location", value: "shelf 5", old: "shelf 4" }]);
  expect(inv.item(store.state, f.t1)?.modified_at).toBeGreaterThan(inv.item(store.state, f.t1)!.added_at!);
});

test("a location in use cannot be deleted, and the error names the items", async () => {
  const f = await fixture();
  await expect(act.deleteLocation(store, f.cold)).rejects.toThrow("in use by Tent 1, Tent 2");
  await act.updateItem(store, f.stove, { home_location_id: null });
  await act.deleteLocation(store, f.warm);
  expect(inv.locations(store.state).map((l) => l.name)).toEqual(["Cold locker"]);
  expect(inv.locationName(store.state, f.warm)).toBe("Warm locker"); // hidden from pickers, still named
});

test("shelf labels are the ones in use, optionally within one location", async () => {
  const f = await fixture();
  await act.updateItem(store, f.stove, { sub_location: "bin 2" });
  await act.updateItem(store, f.t2, { sub_location: "shelf 10" });
  // Numbers in labels sort as numbers: shelf 4 before shelf 10.
  expect(inv.subLocations(store.state)).toEqual(["bin 2", "shelf 4", "shelf 10"]);
  expect(inv.subLocations(store.state, f.cold)).toEqual(["shelf 4", "shelf 10"]);
});

test("group settings are created once, then changed", async () => {
  await act.setGroup(store, { name: "10th Richmond", code_url: "https://example.org" });
  await act.setGroup(store, { name: "10th Richmond Sea Scouts" });
  expect(inv.group(store.state)).toMatchObject({
    name: "10th Richmond Sea Scouts",
    code_url: "https://example.org",
  });
  expect(store.pending.map((e) => e.type)).toEqual(["created", "field_changed"]);
});

test("missing is a field, filterable, and does not change status (FR-INV-19)", async () => {
  const f = await fixture();
  await act.markMissing(store, f.stove);
  expect(inv.item(store.state, f.stove)).toMatchObject({ missing: true, status: "in" });
  const names = (filter: inv.Filter) => inv.search(store.state, filter).map((i) => i.name);
  expect(names({ status: "missing" })).toEqual(["Stove"]);
  expect(names({ status: "in" })).toEqual(["Stove", "Tent 1", "Tent 2"]);
  await act.seen(store, f.stove);
  expect(inv.item(store.state, f.stove)?.missing).toBe(false);
  // Seen again records nothing.
  const before = store.pending.length;
  await act.seen(store, f.stove);
  expect(store.pending.length).toBe(before);
});

test("a merged duplicate leaves the list, and its sticker finds the survivor (FR-INV-13)", async () => {
  const f = await fixture();
  await act.bindCode(store, "ABCDEFGH23", f.t1);
  await act.bindCode(store, "BCDEFGHJ34", f.t2);
  await act.mergeItem(store, f.t1, f.t2);

  expect(inv.search(store.state, {}).map((i) => i.name)).toEqual(["Stove", "Tent 2"]);
  expect(inv.resolveItem(store.state, f.t1)).toBe(f.t2);
  expect(inv.resolveItem(store.state, f.t2)).toBe(f.t2);
  expect(inv.aliases(store.state, f.t2)).toEqual([f.t2, f.t1]);
  expect(inv.codesFor(store.state, f.t2).map((c) => c.id)).toEqual(["BCDEFGHJ34", "ABCDEFGH23"]);
  expect(inv.codeStatus(store.state, "ABCDEFGH23")).toBe("assigned");
  expect(inv.codeStatus(store.state, "BCDEFGHJ34")).toBe("assigned");
  expect(store.pending.at(-1)?.payload).toEqual({ field: "merged_into", value: f.t2, old: null });

  await act.unmergeItem(store, f.t1);
  expect(inv.search(store.state, {}).map((i) => i.name)).toEqual(["Stove", "Tent 1", "Tent 2"]);
  expect(inv.currentCode(store.state, f.t1)?.id).toBe("ABCDEFGH23");
});

test("a merge follows a chain, and refuses a loop", async () => {
  const f = await fixture();
  await act.mergeItem(store, f.t1, f.t2);
  await act.mergeItem(store, f.t2, f.stove);
  expect(inv.resolveItem(store.state, f.t1)).toBe(f.stove);
  expect(inv.aliases(store.state, f.stove)).toEqual([f.stove, f.t2, f.t1]);
  await act.unmergeItem(store, f.t2);
  // t1 still points at t2, so t2 cannot point back: a survivor is never itself merged.
  await expect(act.mergeItem(store, f.t2, f.t1)).rejects.toThrow("already merged");
});

test("merging needs an Admin and two items that are in, unretired and unmerged", async () => {
  const f = await fixture();
  await expect(act.mergeItem(store, f.t1, f.t1)).rejects.toThrow("itself");
  await expect(act.mergeItem(store, f.t1, "nope")).rejects.toThrow("no such item");
  await act.retireItem(store, f.stove);
  await expect(act.mergeItem(store, f.t1, f.stove)).rejects.toThrow("retired");
  await act.mergeItem(store, f.t1, f.t2);
  await expect(act.mergeItem(store, f.t1, f.t2)).rejects.toThrow("already merged");
  await store.setMeta({ user: { id: "carol", name: "Carol", role: "user", active: true } });
  await expect(act.mergeItem(store, f.t2, f.t1)).rejects.toThrow("Admins only");
});

test("a number the server sent as a whole number still reads as text (FR-INV-23)", async () => {
  // Events written before numbers were text hold an integer, and the snapshot
  // carries it through. Reading it as a string is what blanked the app.
  await store.bootstrap(
    {
      item: {
        tents: { name: "4-person tent", generic: true },
        u1: { parent_id: "tents", number: 10 },
        u2: { parent_id: "tents", number: 2 },
      },
    },
    1,
  );
  expect(inv.unitsOf(store.state, "tents").map(inv.numberOf)).toEqual(["2", "10"]);
  expect(inv.displayName(store.state, inv.item(store.state, "u1")!)).toBe("4-person tent #10");
  expect(inv.numberTaken(store.state, "tents", "2")).toBe(true);
  expect(inv.nextNumber(store.state, "tents")).toBe("11");
});

test("a deleted item leaves every list, and its record still names it (FR-INV-32)", async () => {
  const f = await withUnits();
  await act.deleteItem(store, f.t1);
  expect(inv.items(store.state).map((i) => i.name)).not.toContain("Tent 1");
  expect(names({})).toEqual([
    "4-person tent #1",
    "4-person tent #2",
    "4-person tent #7 (patched fly)",
    "Stove",
    "Tent 2",
  ]);
  expect(names({ retired: true })).toEqual([]);
  expect(inv.rows(store.state, {}).map((r) => r.name)).toEqual(["4-person tent", "Stove", "Tent 2"]);
  // The row stays, so the item's own page and an old reference can still name it.
  expect(inv.item(store.state, f.t1)).toMatchObject({ name: "Tent 1", deleted: true });
  expect(inv.nameOf(store.state, f.t1)).toBe("Tent 1");
});

test("deleting an item releases its codes, current and replaced (FR-INV-32, FR-TAG-14)", async () => {
  const f = await fixture();
  await act.bindCode(store, "ABCDEFGH23", f.t1);
  await act.bindCode(store, "BCDEFGHJ34", f.t1);
  await act.deleteItem(store, f.t1);
  expect(inv.codesFor(store.state, f.t1)).toEqual([]);
  expect(inv.codeStatus(store.state, "ABCDEFGH23")).toBe("unassigned");
  expect(inv.codeStatus(store.state, "BCDEFGHJ34")).toBe("unassigned");
  // The sticker goes on the item that is real.
  await act.bindCode(store, "BCDEFGHJ34", f.t2);
  expect(inv.currentCode(store.state, f.t2)?.id).toBe("BCDEFGHJ34");
});

test("a stack with a missing count cannot be deleted (FR-INV-84)", async () => {
  const pegs = await act.createPool(store, { name: "Pegs" }, 10);
  await mv.checkOutPool(store, pegs, { count: 1 });
  await mv.markPoolMissing(store, pegs, { count: 1 });
  await expect(act.deleteItem(store, pegs)).rejects.toThrow("mark it found or write it off first");
});

test("a deleted unit leaves its generic's row and does not retire it (FR-INV-32)", async () => {
  const f = await withUnits();
  await act.deleteItem(store, f.u1);
  const row = inv.rows(store.state, {})[0] as inv.GenericRow;
  expect(row.units.map((u) => u.id)).toEqual([f.u2, f.u3]);
  expect(inv.unitsOf(store.state, f.tents).map((u) => u.id)).toEqual([f.u2, f.u3]);
  expect(inv.item(store.state, f.tents)?.retired).toBeUndefined();
});

test("deleting needs an Admin, an item that is in, and a generic with no units (FR-INV-32)", async () => {
  const f = await withUnits();
  await expect(act.deleteItem(store, "nope")).rejects.toThrow("no such item");
  await expect(act.deleteItem(store, f.tents)).rejects.toThrow("delete its units first");
  await checkOut(store, f.t1, { event: "Fall Camp" });
  await expect(act.deleteItem(store, f.t1)).rejects.toThrow("return it first");
  await act.mergeItem(store, f.t2, f.stove);
  await expect(act.deleteItem(store, f.t2)).rejects.toThrow("merged into another");
  // A retired item may go: retiring is for gear written off, deleting for a record made in error.
  await act.retireItem(store, f.stove);
  await act.deleteItem(store, f.stove);
  expect(inv.item(store.state, f.stove)?.deleted).toBe(true);
  // The generic goes once every unit has. Tent 1 is out, so it stays.
  for (const u of [f.u1, f.u2, f.u3]) await act.deleteItem(store, u);
  await act.deleteItem(store, f.tents);
  expect(inv.rows(store.state, {}).map((r) => r.name)).toEqual(["Tent 1"]);

  await store.setMeta({ user: { id: "carol", name: "Carol", role: "user", active: true } });
  await expect(act.deleteItem(store, f.t1)).rejects.toThrow("Admins only");
});

test("hasGearOut covers a single item, a stack and a generic with a unit out (FR-INV-32)", async () => {
  const f = await withUnits();
  const bowls = await act.createPool(store, { name: "Bowls" }, 20);
  const out = (id: string) => inv.hasGearOut(store.state, inv.item(store.state, id)!);
  expect([out(f.t1), out(f.tents), out(bowls)]).toEqual([false, false, false]);
  await checkOut(store, f.t1, {});
  expect(out(f.t1)).toBe(true);
  await checkOut(store, f.u1, {});
  expect(out(f.tents)).toBe(true);
  await mv.checkOutPool(store, bowls, { count: 3 });
  expect(out(bowls)).toBe(true);
  expect(inv.item(store.state, bowls)?.status).toBe("in");
});

test("a stack with gear out cannot be deleted until it is back (FR-INV-32)", async () => {
  const bowls = await act.createPool(store, { name: "Bowls" }, 20);
  await mv.checkOutPool(store, bowls, { count: 3 });
  await expect(act.deleteItem(store, bowls)).rejects.toThrow("return it first");
  expect(inv.item(store.state, bowls)?.deleted).toBeUndefined();
  await mv.checkInPool(store, bowls, { count: 3 });
  await act.deleteItem(store, bowls);
  expect(inv.item(store.state, bowls)?.deleted).toBe(true);
});

test("a unit's category is its generic's, not its own (FR-SET-07)", async () => {
  const f = await withUnits();
  const tents = await act.createCategory(store, "Tents");
  await act.updateItem(store, f.tents, { category_ids: [tents] });
  expect(inv.categoriesOf(store.state, inv.item(store.state, f.tents)!)).toEqual([tents]);
  expect(inv.categoriesOf(store.state, inv.item(store.state, f.u1)!)).toEqual([tents]);
  expect(inv.categoriesOf(store.state, inv.item(store.state, f.stove)!)).toEqual([]);
});

test("an item can carry several categories, listed under all of them (FR-SET-07)", async () => {
  const f = await fixture();
  const camp = await act.createCategory(store, "Camp kitchen");
  const cold = await act.createCategory(store, "Cold weather");
  await act.updateItem(store, f.stove, { category_ids: [camp, cold] });
  expect(inv.categoriesOf(store.state, inv.item(store.state, f.stove)!)).toEqual([camp, cold]);
  expect(inv.categoryNames(store.state, inv.item(store.state, f.stove)!)).toBe("Camp kitchen, Cold weather");

  const groups = inv
    .byCategory(store.state, inv.rows(store.state, {}))
    .map((g) => [g.category?.name ?? null, g.rows.map((r) => r.name)]);
  expect(groups).toEqual([
    ["Camp kitchen", ["Stove"]],
    ["Cold weather", ["Stove"]],
    [null, ["Tent 1", "Tent 2"]],
  ]);

  const names = (filter: inv.Filter) => inv.search(store.state, filter).map((i) => inv.displayName(store.state, i));
  expect(names({ category_id: camp })).toEqual(["Stove"]);
  expect(names({ category_id: cold })).toEqual(["Stove"]);
});

test("an old item resolves category_id until category_ids is written, even to empty (FR-SET-07)", async () => {
  const f = await fixture();
  const camp = await act.createCategory(store, "Camp kitchen");
  // As an old device would have recorded it, before category_ids existed.
  await store.record({
    entity_type: "item",
    entity_id: f.stove,
    type: "field_changed",
    actor_id: "alice",
    payload: { field: "category_id", value: camp, old: null },
  });
  expect(inv.categoriesOf(store.state, inv.item(store.state, f.stove)!)).toEqual([camp]);

  await act.updateItem(store, f.stove, { category_ids: [] });
  expect(inv.categoriesOf(store.state, inv.item(store.state, f.stove)!)).toEqual([]);
});

test("search by category matches units through their generic (FR-SET-07)", async () => {
  const f = await withUnits();
  const tents = await act.createCategory(store, "Tents");
  await act.updateItem(store, f.tents, { category_ids: [tents] });
  const names = (filter: inv.Filter) => inv.search(store.state, filter).map((i) => inv.displayName(store.state, i));
  expect(names({ category_id: tents })).toEqual([
    "4-person tent #1",
    "4-person tent #2",
    "4-person tent #7 (patched fly)",
  ]);
  expect(names({ category_id: f.cold })).toEqual([]);
});

test("byCategory groups by category name, uncategorised last, empty groups left out (FR-SET-07)", async () => {
  const f = await fixture();
  const camp = await act.createCategory(store, "Camp kitchen");
  await act.createCategory(store, "Shelter"); // never used: its group should not appear
  await act.updateItem(store, f.stove, { category_ids: [camp] });
  const groups = inv
    .byCategory(store.state, inv.rows(store.state, {}))
    .map((g) => [g.category?.name ?? null, g.rows.map((r) => r.name)]);
  expect(groups).toEqual([
    ["Camp kitchen", ["Stove"]],
    [null, ["Tent 1", "Tent 2"]],
  ]);
});

test("a row whose category was deleted since counts as no category (FR-SET-07)", async () => {
  const f = await fixture();
  const camp = await act.createCategory(store, "Camp kitchen");
  await act.updateItem(store, f.stove, { category_ids: [camp] });
  // Deleted from another device, while this one still has an item pointing at it.
  await store.record({
    entity_type: "category",
    entity_id: camp,
    type: "field_changed",
    actor_id: "alice",
    payload: { field: "deleted", value: true, old: null },
  });
  const groups = inv
    .byCategory(store.state, inv.rows(store.state, {}))
    .map((g) => [g.category?.name ?? null, g.rows.map((r) => r.name)]);
  expect(groups).toEqual([[null, ["Stove", "Tent 1", "Tent 2"]]]);
});

test("deleting a category in use takes it off the items and keeps their others (FR-SET-12)", async () => {
  const f = await withUnits();
  const tents = await act.createCategory(store, "Tents");
  const camping = await act.createCategory(store, "Camping");
  await act.updateItem(store, f.tents, { category_ids: [tents, camping] });
  expect(inv.categoryItems(store.state, tents).map((it) => it.name)).toEqual(["4-person tent"]);
  await act.deleteCategory(store, tents);
  expect(inv.categories(store.state).map((c) => c.name)).toEqual(["Camping"]);
  expect(inv.categoriesOf(store.state, inv.item(store.state, f.tents)!)).toEqual([camping]);
});

test("the Needs filter finds single items, units and pools that lack a code, a location or a shelf (FR-INV-51)", async () => {
  const f = await withUnits();
  await act.createItem(store, { name: "Lantern" });
  await act.createPool(store, { name: "Bowls" }, 10);
  const shelved = await act.createPool(store, { name: "Mugs", home_location_id: f.cold, sub_location: "shelf 2" }, 4);
  const empty = await act.createGeneric(store, { name: "Pegs", home_location_id: f.cold });
  await act.bindCode(store, "ABCDEFGH23", f.t1);
  await act.bindCode(store, "ABCDEFGH24", f.u1);
  await act.bindCode(store, "ABCDEFGH25", shelved);
  await act.updateItem(store, f.u2, { sub_location: "shelf 9" });
  const listed = (needs: inv.Needs) =>
    inv.rows(store.state, { needs }).map((r) => (r.kind === "generic" ? [r.name, r.units.length] : r.name));

  expect(listed("code")).toEqual(expect.arrayContaining(["Bowls", "Lantern", "Stove", "Tent 2", ["4-person tent", 2]]));
  expect(listed("code")).not.toContain("Tent 1");
  expect(listed("code")).not.toContain("Mugs");
  expect(listed("location")).toEqual(expect.arrayContaining(["Lantern", "Bowls"]));
  expect(listed("location")).not.toContain("Tent 1");
  expect(listed("shelf")).toEqual(expect.arrayContaining(["Lantern", "Bowls", "Stove"]));
  expect(listed("shelf")).not.toContain("Tent 1");
  expect(listed("shelf")).not.toContain("Mugs");
  expect(listed("shelf")).toContainEqual(["4-person tent", 2]);
  expect(inv.search(store.state, { needs: "shelf" }).map((i) => i.id)).not.toContain(f.u2);
  expect(inv.rows(store.state, {}).map((r) => r.item.id)).toContain(empty);
  for (const needs of ["code", "location", "shelf"] as const)
    expect(inv.rows(store.state, { needs }).map((r) => r.item.id)).not.toContain(empty);

  await act.releaseCode(store, "ABCDEFGH23");
  expect(listed("code")).toContain("Tent 1");
});

test("the Needs filter counts a blank shelf and a deleted location as not set (FR-INV-51)", async () => {
  const f = await fixture();
  const stored = await act.createItem(store, {
    name: "Rope",
    home_location_id: "no-such-location",
    sub_location: "  ",
  });
  const ids = (needs: inv.Needs) => inv.search(store.state, { needs }).map((i) => i.id);
  expect(ids("shelf")).toContain(stored);
  expect(ids("location")).toContain(stored);
  expect(ids("location")).not.toContain(f.t1);
});

test("a unit with no date of its own uses its generic's, and says so (FR-INV-56)", async () => {
  const tents = await act.createGeneric(store, { name: "Tent", purchase_date: "2021-05-01" });
  const u1 = await act.createUnit(store, { parent_id: tents, number: "1" });
  const u2 = await act.createUnit(store, { parent_id: tents, number: "2" });
  await act.updateItem(store, u2, { purchase_date: "2023-06-02" });

  const generic = inv.item(store.state, tents)!;
  expect(inv.purchaseOf(store.state, inv.item(store.state, u1)!)).toMatchObject({
    date: "2021-05-01",
    generic: { id: tents },
  });
  expect(inv.purchaseOf(store.state, inv.item(store.state, u2)!)).toEqual({ date: "2023-06-02" });
  expect(inv.purchaseOf(store.state, generic)).toEqual({ date: "2021-05-01" });

  await act.updateItem(store, u2, { purchase_date: "" });
  expect(inv.purchaseOf(store.state, inv.item(store.state, u2)!)?.generic?.id).toBe(tents);
});

test("a unit with no description of its own uses its generic's, and says so (FR-INV-82)", async () => {
  const tents = await act.createGeneric(store, { name: "Tent", description: "Four poles" });
  const u1 = await act.createUnit(store, { parent_id: tents, number: "1" });
  const u2 = await act.createUnit(store, { parent_id: tents, number: "2" });
  await act.updateItem(store, u2, { description: "Torn fly" });

  expect(inv.descriptionOf(store.state, inv.item(store.state, u1)!)).toMatchObject({
    text: "Four poles",
    generic: { id: tents },
  });
  expect(inv.descriptionOf(store.state, inv.item(store.state, u2)!)).toEqual({ text: "Torn fly" });
  expect(inv.descriptionOf(store.state, inv.item(store.state, tents)!)).toEqual({ text: "Four poles" });

  const bare = await act.createGeneric(store, { name: "Tarp" });
  const u3 = await act.createUnit(store, { parent_id: bare, number: "1" });
  expect(inv.descriptionOf(store.state, inv.item(store.state, u3)!)).toBeNull();
});

test("making an item generic moves its description to the generic; makeSingle keeps the unit's own (FR-INV-82)", async () => {
  const { stove } = await fixture();
  await act.updateItem(store, stove, { description: "Propane" });
  const genericId = await act.makeGeneric(store, stove);
  expect(inv.item(store.state, genericId)?.description).toBe("Propane");
  expect(inv.item(store.state, stove)?.description ?? null).toBeNull();
  expect(inv.descriptionOf(store.state, inv.item(store.state, stove)!)?.generic?.id).toBe(genericId);

  await act.updateItem(store, stove, { description: "Dented" });
  await act.makeSingle(store, genericId);
  expect(inv.item(store.state, stove)?.description).toBe("Dented");
});

test("making an item generic moves its date to the generic and leaves the unit with none (FR-INV-56)", async () => {
  const { stove } = await fixture();
  await act.updateItem(store, stove, { purchase_date: "2020-01-02" });
  const genericId = await act.makeGeneric(store, stove);
  expect(inv.item(store.state, genericId)?.purchase_date).toBe("2020-01-02");
  expect(inv.item(store.state, stove)?.purchase_date ?? null).toBeNull();
  expect(inv.purchaseOf(store.state, inv.item(store.state, stove)!)?.generic?.id).toBe(genericId);
  const [more] = await act.addUnits(store, genericId, 1);
  expect(inv.item(store.state, more!)?.purchase_date ?? null).toBeNull();
});

test("going back to single, the unit's own date wins over the generic's (FR-INV-33)", async () => {
  const tents = await act.createGeneric(store, { name: "Tent", purchase_date: "2021-05-01" });
  const u1 = await act.createUnit(store, { parent_id: tents, number: "1" });
  await act.updateItem(store, u1, { purchase_date: "2023-06-02" });
  await act.makeSingle(store, tents);
  expect(inv.item(store.state, u1)?.purchase_date).toBe("2023-06-02");
});

test("categoriesOf lists categories by name, whatever order the item stores them (FR-SET-07)", async () => {
  const a = await act.createCategory(store, "Alpha");
  const b = await act.createCategory(store, "Bravo");
  const id = await act.createItem(store, { name: "Stove", category_ids: [b] });
  await act.updateItem(store, id, { category_ids: [a, b] });

  expect(inv.item(store.state, id)?.category_ids).toEqual([b, a]);
  expect(inv.categoriesOf(store.state, inv.item(store.state, id)!)).toEqual([a, b]);
});

test("a booking by count on the generic stops a counted pool until it has ended (FR-INV-40)", async () => {
  const generic = await act.createGeneric(store, { name: "Fly" });
  await act.addUnits(store, generic, 2);
  await createReservation(store, {
    event: "Fall Camp",
    starts: "2026-10-02",
    ends: "2026-10-04",
    items: [],
    generics: [{ item_id: generic, quantity: 2 }],
  });

  expect(inv.poolBlockers(store.state, generic, TODAY)).toEqual(["booked by count on an event"]);
  expect(inv.poolBlockers(store.state, generic, "2026-10-05")).toEqual([]);
});

test("a past booking of a unit does not stop a counted pool (FR-INV-40)", async () => {
  const generic = await act.createGeneric(store, { name: "Fly" });
  const [u1] = await act.addUnits(store, generic, 1);
  await createReservation(store, {
    event: "Fall Camp",
    starts: "2026-10-02",
    ends: "2026-10-04",
    items: [u1!],
    generics: [],
  });

  expect(inv.poolBlockers(store.state, generic, "2026-10-04")).toEqual(["#1 is on an event"]);
  expect(inv.poolBlockers(store.state, generic, "2026-10-05")).toEqual([]);
});

test("a unit that absorbed a used duplicate is not unused (FR-INV-40)", async () => {
  const generic = await act.createGeneric(store, { name: "Fly" });
  const [u1, u2] = (await act.addUnits(store, generic, 2)) as [string, string];
  const dup = await act.createItem(store, { name: "Fly dup" });
  await raiseTicket(store, dup, "torn");
  await addNote(store, { entity_type: "item", entity_id: u2 }, "x");
  await act.mergeItem(store, dup, u1);

  expect(inv.poolBlockers(store.state, generic, TODAY)).toEqual(["#1 has a repair ticket", "#2 has notes"]);
});
