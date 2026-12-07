import { IDBFactory } from "fake-indexeddb";
import { beforeEach, expect, test } from "vitest";
import * as act from "./actions";
import { openDb } from "./db";
import * as inv from "./inventory";
import { Store } from "./store";

let store: Store;
let clock = 1_000;

beforeEach(async () => {
  clock = 1_000;
  store = await Store.open(await openDb("test", new IDBFactory()), () => clock++);
  await store.setMeta({ user: { id: "alice", name: "Alice", role: "admin", active: true } });
});

test("writing a field on an id that does not exist is refused, not silently recorded", async () => {
  await expect(act.retireItem(store, "nope")).rejects.toThrow("no such item");
  await expect(act.renameLocation(store, "nope", "New name")).rejects.toThrow("no such location");
  await expect(act.renameCategory(store, "nope", "New name")).rejects.toThrow("no such category");
  expect(store.pending).toEqual([]);
});

test("addUnits makes the units in order, numbered on from the last", async () => {
  const empty = await act.createGeneric(store, { name: "Tent" });
  expect(await act.addUnits(store, empty, 2)).toHaveLength(2);
  const mixed = await act.createGeneric(store, { name: "Fly" });
  await act.addUnit(store, mixed, "A");
  await act.addUnit(store, mixed, "3");
  const ids = await act.addUnits(store, mixed, 2);
  expect(ids.map((id) => inv.item(store.state, id)?.number)).toEqual(["4", "5"]);
  const [third] = await act.addUnits(store, empty, 1);
  expect(inv.item(store.state, third!)?.number).toBe("3");
});

test("addUnits refuses a count outside 1 to 100 or not whole", async () => {
  const g = await act.createGeneric(store, { name: "Tent" });
  for (const n of [0, 101, 1.5]) await expect(act.addUnits(store, g, n)).rejects.toThrow("count must be");
  expect(store.pending.filter((e) => e.type === "created")).toHaveLength(1);
});

test("makeSingle on a generic with no units keeps its capacity", async () => {
  const g = await act.createGeneric(store, { name: "Tank", capacity: { value: 20, unit: "lb" } });
  const id = await act.makeSingle(store, g);
  expect(inv.item(store.state, id)?.capacity).toEqual({ value: 20, unit: "lb" });
});

test("editedFields keeps only what the person changed, comparing lists, weights and blanks by value", () => {
  const original: act.ItemInput = {
    name: "Tent 1",
    description: "",
    home_location_id: null,
    home_user_id: null,
    sub_location: "Shelf 1",
    purchase_date: "",
    category_ids: ["a", "b"],
    empty_weight: { value: 18, unit: "lb" },
    capacity: null,
  };
  expect(act.editedFields(original, { ...original })).toEqual({});
  expect(
    act.editedFields(original, {
      ...original,
      category_ids: ["b", "a"],
      empty_weight: { value: 18, unit: "lb" },
      description: null as unknown as string,
      name: "Tent 1 ",
    }),
  ).toEqual({});
  expect(
    act.editedFields(original, {
      ...original,
      description: "Poles in the bag",
      empty_weight: { value: 18, unit: "kg" },
    }),
  ).toEqual({ description: "Poles in the bag", empty_weight: { value: 18, unit: "kg" } });
  expect(act.editedFields(original, { ...original, category_ids: ["a"], capacity: { value: 20, unit: "lb" } })).toEqual(
    { category_ids: ["a"], capacity: { value: 20, unit: "lb" } },
  );
});

const categoryEvents = () =>
  store.pending.filter((e) => e.type === "field_changed" && e.payload.field === "category_ids");

test("a category change records what was added and removed since the form opened, so another phone's change meanwhile stands (FR-SET-07)", async () => {
  const a = await act.createCategory(store, "Alpha");
  const b = await act.createCategory(store, "Bravo");
  const c = await act.createCategory(store, "Charlie");
  const id = await act.createItem(store, { name: "Stove", category_ids: [a] });
  await act.updateItem(store, id, { category_ids: [a, b] });
  await act.updateItem(store, id, { category_ids: [a, c] }, [a]);

  expect(inv.categoriesOf(store.state, inv.item(store.state, id)!)).toEqual([a, b, c]);
  expect(categoryEvents().at(-1)?.payload).toEqual({
    field: "category_ids",
    value: [a, b, c],
    old: [a, b],
    added: [c],
    removed: [],
  });
});

test("an addition and a removal in one save are one event", async () => {
  const a = await act.createCategory(store, "Alpha");
  const b = await act.createCategory(store, "Bravo");
  const id = await act.createItem(store, { name: "Stove", category_ids: [a] });
  await act.updateItem(store, id, { category_ids: [b] }, [a]);

  expect(categoryEvents().map((e) => e.payload)).toEqual([
    { field: "category_ids", value: [b], old: [a], added: [b], removed: [a] },
  ]);
  expect(inv.categoriesOf(store.state, inv.item(store.state, id)!)).toEqual([b]);
});

test("removing a category another phone already removed records nothing", async () => {
  const a = await act.createCategory(store, "Alpha");
  const b = await act.createCategory(store, "Bravo");
  const id = await act.createItem(store, { name: "Stove", category_ids: [a, b] });
  await act.updateItem(store, id, { category_ids: [b] });
  const before = store.pending.length;
  await act.updateItem(store, id, { category_ids: [b] }, [a, b]);

  expect(store.pending.length).toBe(before);
});
