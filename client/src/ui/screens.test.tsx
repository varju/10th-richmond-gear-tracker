import { act as reactAct, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { IDBFactory } from "fake-indexeddb";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "../App";
import * as act from "../lib/actions";
import { createApi } from "../lib/api";
import { openDb } from "../lib/db";
import * as inv from "../lib/inventory";
import { checkOut } from "../lib/movement";
import * as rep from "../lib/repairs";
import * as res from "../lib/reservations";
import { depth, navigate } from "../lib/router";
import { Store } from "../lib/store";
import { unsaved } from "../lib/unsaved";
import { printCodes } from "./codeTestKit";
import { stopWebCamera, webCamera } from "./scanTestKit";
import { desk } from "./widthTestKit";

// The decoder, fed what the camera sees next.
const decoder = vi.hoisted(() => ({ next: [] as string[] }));
vi.mock("zxing-wasm/reader", () => ({
  prepareZXingModule: () => {},
  readBarcodes: async () => {
    const text = decoder.next.shift();
    return text ? [{ text }] : [];
  },
}));

// The screens against a real store, with no server to talk to.
const T0 = 1_756_684_800_000;
let store: Store;
let clock: number;

const offline = async (): Promise<Response> => {
  throw new TypeError("Failed to fetch");
};

// The test DOM has no localStorage; a Map stands in.
if (!window.localStorage) {
  const memory = new Map<string, string>();
  const shim: Pick<Storage, "getItem" | "setItem" | "removeItem" | "clear"> = {
    getItem: (k) => memory.get(k) ?? null,
    setItem: (k, v) => void memory.set(k, v),
    removeItem: (k) => void memory.delete(k),
    clear: () => memory.clear(),
  };
  Object.defineProperty(window, "localStorage", { value: shim, configurable: true });
}

beforeEach(async () => {
  clock = T0;
  navigate("/");
  window.localStorage.clear();
  store = await Store.open(await openDb("test", new IDBFactory()), () => clock++);
  await store.setMeta({ token: "t", user: { id: "u1", name: "Alice", role: "admin", active: true }, cursor: 1 });
});

afterEach(() => {
  decoder.next.length = 0;
  stopWebCamera();
});

async function fixture() {
  const cold = await act.createLocation(store, "Cold locker");
  const warm = await act.createLocation(store, "Warm locker");
  const t1 = await act.createItem(store, { name: "Tent 1", home_location_id: cold, sub_location: "shelf 4" });
  const stove = await act.createItem(store, { name: "Stove", home_location_id: warm });
  return { cold, warm, t1, stove };
}

const mount = (fetchFn: typeof fetch = offline, base = "") =>
  render(<App store={store} api={createApi({ fetch: fetchFn, base, token: () => store.meta.token })} now={() => T0} />);

const rows = () => screen.getAllByRole("listitem").map((li) => within(li).getByRole("link").textContent);

// Categories starts folded; open it before ticking a box or reaching New category.
const openCategories = (user: ReturnType<typeof userEvent.setup>) => user.click(screen.getByText(/^Categories ·/));

test("the list narrows by query and by location", async () => {
  const f = await fixture();
  navigate("/items");
  mount();
  const user = userEvent.setup();
  expect(screen.getByText("2 items")).toBeInTheDocument();
  expect(rows()).toEqual(["StoveWarm locker", "Tent 1Cold locker / shelf 4"]);
  expect(screen.getByRole("main")).toContainElement(screen.getByLabelText("Search"));

  await user.type(screen.getByLabelText("Search"), "tent");
  expect(rows()).toEqual(["Tent 1Cold locker / shelf 4"]);
  expect(screen.getByText("1 item")).toBeInTheDocument();

  await user.clear(screen.getByLabelText("Search"));
  await user.selectOptions(screen.getByLabelText("Location"), f.warm);
  expect(rows()).toEqual(["StoveWarm locker"]);
});

test("an open ticket badges the row and counts on the home screen (FR-REP-05)", async () => {
  const f = await fixture();
  await rep.raiseTicket(store, f.t1, "zipper broken");
  navigate("/items");
  mount();
  const user = userEvent.setup();
  expect(rows()).toEqual(["StoveWarm locker", "Tent 1RepairCold locker / shelf 4"]);

  await user.click(screen.getByRole("button", { name: "Back" }));
  await user.click(screen.getByRole("button", { name: "Menu" }));
  await user.click(screen.getByRole("link", { name: "Reports" }));
  await user.click(screen.getByRole("link", { name: "Needs repair · 1" }));
  expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("Needs repair");
  // The ticket is in the open list and again in the history below it.
  expect(screen.getAllByRole("link", { name: /Tent 1/ })[0]).toHaveTextContent("Open · zipper broken");
});

test("editing an item records the change and shows it", async () => {
  const f = await fixture();
  navigate("/items");
  mount();
  const user = userEvent.setup();
  await user.click(screen.getByRole("link", { name: /Tent 1/ }));
  expect(location.pathname).toBe(`/items/${f.t1}`);
  expect(screen.getByRole("heading", { level: 2 })).toHaveTextContent("Tent 1");

  await user.click(screen.getByRole("button", { name: "Edit" }));
  const before = store.pending.length;
  await user.type(screen.getByLabelText("Bought on"), "2024-03-01");
  await user.click(screen.getByRole("button", { name: "Save" }));

  await screen.findByText("2024-03-01");
  const added = store.pending.slice(before);
  expect(added.map((e) => [e.type, e.payload])).toEqual([
    ["field_changed", { field: "purchase_date", value: "2024-03-01", old: null }],
  ]);
});

test("retiring hides an item until retired items are asked for", async () => {
  await fixture();
  navigate("/items");
  mount();
  const user = userEvent.setup();
  await user.click(screen.getByRole("link", { name: /Stove/ }));
  await user.click(screen.getByRole("button", { name: "Edit" }));
  await user.click(screen.getByLabelText("Retired"));
  await user.click(screen.getByRole("button", { name: "Save" }));
  expect(await screen.findByText("Retired. Cannot be checked out.")).toBeInTheDocument();

  await user.click(screen.getByRole("button", { name: "Back" }));
  expect(rows()).toEqual(["Tent 1Cold locker / shelf 4"]);
  await user.click(screen.getByLabelText("Show retired"));
  expect(rows()).toEqual(["StoveWarm locker"]);

  // The same checkbox brings it back.
  await user.click(screen.getByRole("link", { name: /Stove/ }));
  await user.click(screen.getByRole("button", { name: "Edit" }));
  await user.click(screen.getByLabelText("Retired"));
  await user.click(screen.getByRole("button", { name: "Save" }));
  expect(await screen.findByRole("button", { name: "Check out" })).toBeInTheDocument();
});

test("a new item with a code is created, bound, and the walk goes on", async () => {
  const f = await fixture();
  // A scanned code, so the scanner is the screen behind this one.
  navigate("/scan");
  navigate("/items/new?code=ABCDEFGH23");
  mount();
  const user = userEvent.setup();
  expect(screen.getByText("This QR code will go on this item.")).toBeInTheDocument();
  // Nothing is guessed: the home starts empty.
  expect(screen.getByLabelText("Home location")).toHaveValue("");
  expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();

  const before = store.pending.length;
  await user.type(screen.getByLabelText("Name"), "Tarp");
  await user.selectOptions(screen.getByLabelText("Home location"), f.cold);
  await user.click(screen.getByRole("button", { name: "Save" }));

  await waitFor(() => expect(location.pathname).toBe("/scan"));
  const added = store.pending.slice(before);
  expect(added.map((e) => e.type)).toEqual(["created", "code_bound"]);
  const id = added[0]!.entity_id;
  expect(inv.item(store.state, id)).toMatchObject({ name: "Tarp", home_location_id: f.cold });
  expect(inv.currentCode(store.state, id)?.id).toBe("ABCDEFGH23");
});

test("a new item without a code opens its page", async () => {
  await fixture();
  navigate("/items/new");
  mount();
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Name"), "Tarp");
  await user.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(location.pathname).toMatch(/^\/items\/[0-9A-Z]{26}$/));
  expect(screen.getByRole("heading", { level: 2 })).toHaveTextContent("Tarp");
});

test("Add another keeps the form up; the template checkbox carries the values over", async () => {
  const f = await fixture();
  navigate("/items/new");
  mount();
  const user = userEvent.setup();
  expect(screen.queryByLabelText("Copy values above")).not.toBeInTheDocument();
  await user.click(screen.getByLabelText("Add another after saving"));
  await user.click(screen.getByLabelText("Copy values above"));
  await user.type(screen.getByLabelText("Name"), "Tarp 1");
  await user.selectOptions(screen.getByLabelText("Home location"), f.cold);
  await user.click(screen.getByRole("button", { name: "Save" }));

  expect(await screen.findByText("Saved · Tarp 1")).toBeInTheDocument();
  expect(location.pathname).toBe("/items/new");
  expect(screen.getByLabelText("Home location")).toHaveValue(f.cold);

  await user.clear(screen.getByLabelText("Name"));
  await user.type(screen.getByLabelText("Name"), "Tarp 2");
  await user.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() =>
    expect(
      // oxlint-disable-next-line typescript/require-array-sort-compare
      inv
        .items(store.state)
        .map((i) => i.name)
        .sort(),
    ).toContain("Tarp 2"),
  );
  expect(
    inv
      .items(store.state)
      .filter((i) => i.name?.startsWith("Tarp"))
      .map((i) => i.home_location_id),
  ).toEqual([f.cold, f.cold]);
});

test("Copy values above also carries over We have several of these and its pool fields", async () => {
  await fixture();
  navigate("/items/new");
  mount();
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Name"), "Poles");
  await user.click(screen.getByLabelText("We have several of these"));
  await user.click(screen.getByLabelText("A stack we count"));
  await user.clear(screen.getByLabelText("How many"));
  await user.type(screen.getByLabelText("How many"), "12");
  await user.click(screen.getByLabelText("Add another after saving"));
  await user.click(screen.getByLabelText("Copy values above"));
  await user.click(screen.getByRole("button", { name: "Save" }));

  expect(await screen.findByText("Saved · Poles")).toBeInTheDocument();
  expect(screen.getByLabelText("We have several of these")).toBeChecked();
  expect(screen.getByLabelText("A stack we count")).toBeChecked();
  expect(screen.getByLabelText("How many")).toHaveValue(12);
});

test("unticking Add another hides and resets the Copy values checkbox", async () => {
  await fixture();
  navigate("/items/new");
  mount();
  const user = userEvent.setup();
  await user.click(screen.getByLabelText("Add another after saving"));
  await user.click(screen.getByLabelText("Copy values above"));
  await user.click(screen.getByLabelText("Add another after saving"));
  expect(screen.queryByLabelText("Copy values above")).not.toBeInTheDocument();

  await user.click(screen.getByLabelText("Add another after saving"));
  expect(screen.getByLabelText("Copy values above")).not.toBeChecked();
});

test("Add another on its own clears the form", async () => {
  const f = await fixture();
  navigate("/items/new");
  mount();
  const user = userEvent.setup();
  await user.click(screen.getByLabelText("Add another after saving"));
  await user.type(screen.getByLabelText("Name"), "Tarp 1");
  await user.selectOptions(screen.getByLabelText("Home location"), f.cold);
  await user.click(screen.getByRole("button", { name: "Save" }));

  expect(await screen.findByText("Saved · Tarp 1")).toBeInTheDocument();
  expect(screen.getByLabelText("Name")).toHaveValue("");
  expect(screen.getByLabelText("Home location")).toHaveValue("");
});

test("a new item remembers the last categories picked on this device (FR-SET-07)", async () => {
  await fixture();
  navigate("/items/new");
  const first = mount();
  const user = userEvent.setup();
  await openCategories(user);
  const noCats = within(screen.getByRole("group", { name: "Categories" }));
  expect(noCats.queryAllByRole("checkbox")).toHaveLength(0);
  expect(noCats.getByRole("button", { name: "New category…" })).toBeInTheDocument();
  first.unmount();

  await act.createCategory(store, "Camp kitchen");
  const cold = await act.createCategory(store, "Cold weather");
  navigate("/items/new");
  const second = mount();
  await openCategories(user);
  await user.type(screen.getByLabelText("Name"), "Stove 2");
  await user.click(screen.getByLabelText("Cold weather"));
  await user.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(store.meta.last_category_ids).toEqual([cold]));
  second.unmount();

  navigate("/items/new");
  mount();
  await openCategories(user);
  expect(screen.getByLabelText("Cold weather")).toBeChecked();
  expect(screen.getByLabelText("Camp kitchen")).not.toBeChecked();
});

test("the Categories fold names what's ticked, in the list's order, or reads None", async () => {
  await act.createCategory(store, "Tents");
  await act.createCategory(store, "Camp stoves");
  await fixture();
  navigate("/items/new");
  mount();
  const user = userEvent.setup();
  expect(screen.getByText("Categories · None")).toBeInTheDocument();

  await openCategories(user);
  await user.click(screen.getByLabelText("Tents"));
  expect(screen.getByText("Categories · Tents")).toBeInTheDocument();

  // Camp stoves sorts before Tents, so it leads the summary despite being ticked second.
  await user.click(screen.getByLabelText("Camp stoves"));
  expect(screen.getByText("Categories · Camp stoves, Tents")).toBeInTheDocument();

  await user.click(screen.getByLabelText("Tents"));
  expect(screen.getByText("Categories · Camp stoves")).toBeInTheDocument();
});

test("New category adds one, unnamed items included, and ticks it on the item", async () => {
  await fixture();
  navigate("/items/new");
  mount();
  const user = userEvent.setup();
  await openCategories(user);
  await user.click(screen.getByRole("button", { name: "New category…" }));
  await user.type(screen.getByLabelText("New category"), "Camp kitchen");
  await user.click(screen.getByRole("button", { name: "Add" }));

  expect(await screen.findByLabelText("Camp kitchen")).toBeChecked();
  expect(inv.categories(store.state).map((c) => c.name)).toEqual(["Camp kitchen"]);
});

test("New category with a name already in use ticks the existing one instead of making a second", async () => {
  await act.createCategory(store, "Camp kitchen");
  await fixture();
  navigate("/items/new");
  mount();
  const user = userEvent.setup();
  await openCategories(user);
  await user.click(screen.getByRole("button", { name: "New category…" }));
  await user.type(screen.getByLabelText("New category"), "camp KITCHEN");
  await user.click(screen.getByRole("button", { name: "Add" }));

  expect(await screen.findByLabelText("Camp kitchen")).toBeChecked();
  expect(inv.categories(store.state).map((c) => c.name)).toEqual(["Camp kitchen"]);
});

test("New category rejects a blank name", async () => {
  await fixture();
  navigate("/items/new");
  mount();
  const user = userEvent.setup();
  await openCategories(user);
  await user.click(screen.getByRole("button", { name: "New category…" }));
  expect(screen.getByRole("button", { name: "Add" })).toBeDisabled();
  await user.click(screen.getByRole("button", { name: "Cancel" }));
  expect(screen.queryByLabelText("New category")).not.toBeInTheDocument();
  expect(inv.categories(store.state)).toEqual([]);
});

test("ticking several saves the name and the one in hand as #1 (FR-INV-21, S-BOOT-03)", async () => {
  const f = await fixture();
  navigate("/scan");
  navigate("/items/new?code=ABCDEFGH23");
  mount();
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Name"), "3x3 tarp");
  await user.click(screen.getByLabelText("We have several of these"));
  await user.selectOptions(screen.getByLabelText("Default home"), f.warm);
  await user.click(screen.getByRole("button", { name: "Save" }));

  await waitFor(() => expect(location.pathname).toBe("/scan"));
  const generic = inv.generics(store.state).find((g) => g.name === "3x3 tarp")!;
  const units = inv.unitsOf(store.state, generic.id);
  expect(units.map((u) => inv.displayName(store.state, u))).toEqual(["3x3 tarp #1"]);
  expect(units[0]).toMatchObject({ home_location_id: f.warm });
  expect(inv.currentCode(store.state, units[0]!.id)?.id).toBe("ABCDEFGH23");
});

test("a new generic with How many 3 makes units 1 to 3 at its home and opens the generic (FR-INV-52)", async () => {
  const f = await fixture();
  navigate("/items/new");
  mount();
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Name"), "Trangia");
  await user.click(screen.getByLabelText("We have several of these"));
  await user.selectOptions(screen.getByLabelText("Default home"), f.warm);
  await user.type(screen.getByLabelText("How many"), "3");
  expect(screen.getByText(/Saves the name and that many units, numbered from 1/)).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Save" }));

  const generic = await waitFor(() => {
    const g = inv.generics(store.state).find((x) => x.name === "Trangia");
    expect(g).toBeDefined();
    expect(inv.unitsOf(store.state, g!.id)).toHaveLength(3);
    return g!;
  });
  const units = inv.unitsOf(store.state, generic.id);
  expect(units.map((u) => u.number)).toEqual(["1", "2", "3"]);
  expect(units.every((u) => u.home_location_id === f.warm)).toBe(true);
  await waitFor(() => expect(location.pathname).toBe(`/items/${generic.id}`));
});

test("a blank How many makes no units", async () => {
  await fixture();
  navigate("/items/new");
  mount();
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Name"), "Trangia");
  await user.click(screen.getByLabelText("We have several of these"));
  await user.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(inv.generics(store.state).some((g) => g.name === "Trangia")).toBe(true));
  const generic = inv.generics(store.state).find((g) => g.name === "Trangia")!;
  expect(inv.unitsOf(store.state, generic.id)).toEqual([]);
});

test("a How many of 101 disables Save and says why", async () => {
  await fixture();
  navigate("/items/new");
  mount();
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Name"), "Trangia");
  await user.click(screen.getByLabelText("We have several of these"));
  await user.type(screen.getByLabelText("How many"), "101");
  expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  expect(screen.getByRole("alert")).toHaveTextContent("A whole number from 1 to 100.");
});

test("a How many of 3x is kept as typed and disables Save", async () => {
  await fixture();
  navigate("/items/new");
  mount();
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Name"), "Trangia");
  await user.click(screen.getByLabelText("We have several of these"));
  await user.type(screen.getByLabelText("How many"), "3x");
  expect(screen.getByLabelText("How many")).toHaveValue("3x");
  expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
});

test("choosing a stack we count hides the unit count, and the pool still saves", async () => {
  await fixture();
  navigate("/items/new");
  mount();
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Name"), "Bowls");
  await user.click(screen.getByLabelText("We have several of these"));
  await user.type(screen.getByLabelText("How many"), "3");
  await user.click(screen.getByLabelText("A stack we count"));
  expect(screen.getAllByLabelText("How many")).toHaveLength(1);
  await user.clear(screen.getByLabelText("How many"));
  await user.type(screen.getByLabelText("How many"), "20");
  await user.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(inv.items(store.state).some((i) => i.name === "Bowls")).toBe(true));
  const bowls = inv.items(store.state).find((i) => i.name === "Bowls")!;
  expect(bowls).toMatchObject({ pool: true, pool_in: 20 });
  expect(inv.unitsOf(store.state, bowls.id)).toEqual([]);
});

test("choosing a stack we count saves a pool with a quantity, and takes no code (FR-INV-34)", async () => {
  await fixture();
  navigate("/items/new");
  mount();
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Name"), "Bowls");
  await user.click(screen.getByLabelText("We have several of these"));
  expect(screen.getByLabelText("Labelled one by one")).toBeChecked();
  await user.click(screen.getByLabelText("A stack we count"));
  await user.clear(screen.getByLabelText("How many"));
  await user.type(screen.getByLabelText("How many"), "20");
  await user.click(screen.getByRole("button", { name: "Save" }));

  await waitFor(() => expect(inv.items(store.state).some((i) => i.name === "Bowls")).toBe(true));
  const bowls = inv.items(store.state).find((i) => i.name === "Bowls")!;
  expect(bowls).toMatchObject({ generic: true, pool: true, pool_in: 20 });
  expect(inv.unitsOf(store.state, bowls.id)).toEqual([]);
  expect(inv.codesFor(store.state, bowls.id)).toEqual([]);
});

test("a stack we count is not offered when a code was just scanned; a pool takes no code", async () => {
  await fixture();
  navigate("/scan");
  navigate("/items/new?code=ABCDEFGH23");
  mount();
  const user = userEvent.setup();
  await user.click(screen.getByLabelText("We have several of these"));
  expect(screen.queryByLabelText("A stack we count")).not.toBeInTheDocument();
});

test("back with a half-typed new item asks; Keep editing stays, Save creates it, Discard drops it", async () => {
  await fixture();
  navigate("/items/new");
  mount();
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Back" }));
  expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
  expect(screen.getByText("Gear Tracker")).toBeInTheDocument();

  navigate("/items/new");
  await user.type(await screen.findByLabelText("Name"), "Lantern");
  await user.click(screen.getByRole("button", { name: "Back" }));
  const dialog = await screen.findByRole("alertdialog");
  expect(dialog).toHaveTextContent("Unsaved changes");
  await user.click(within(dialog).getByRole("button", { name: "Keep editing" }));
  expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
  expect(screen.getByLabelText("Name")).toHaveValue("Lantern");

  await user.click(screen.getByRole("button", { name: "Back" }));
  await user.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Save" }));
  await waitFor(() => expect(inv.items(store.state).map((i) => i.name)).toContain("Lantern"));
  expect(await screen.findByText("Gear Tracker")).toBeInTheDocument();

  navigate("/items/new");
  await user.type(await screen.findByLabelText("Name"), "Nope");
  await user.click(screen.getByRole("button", { name: "Back" }));
  await user.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Discard" }));
  expect(await screen.findByText("Gear Tracker")).toBeInTheDocument();
  expect(inv.items(store.state).map((i) => i.name)).not.toContain("Nope");
});

test("back with an unsaved group name asks; Save keeps it and goes home", async () => {
  navigate("/settings/group");
  mount();
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Group name"), "10th Richmond");
  await user.click(screen.getByRole("button", { name: "Back" }));
  const dialog = await screen.findByRole("alertdialog");
  await user.click(within(dialog).getByRole("button", { name: "Save" }));
  await waitFor(() => expect(inv.group(store.state).name).toBe("10th Richmond"));
  expect(await screen.findByText("Gear Tracker")).toBeInTheDocument();
  expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
});

test("back with a location typed but not added asks; Discard drops it", async () => {
  await fixture();
  navigate("/settings/locations");
  mount();
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("New location"), "Dry locker");
  await user.click(screen.getByRole("button", { name: "Back" }));
  const dialog = await screen.findByRole("alertdialog");
  await user.click(within(dialog).getByRole("button", { name: "Discard" }));
  expect(await screen.findByText("Gear Tracker")).toBeInTheDocument();
  expect(inv.locations(store.state).map((l) => l.name)).toEqual(["Cold locker", "Warm locker"]);
});

test("Enter in the new-name box adds it", async () => {
  await fixture();
  navigate("/settings/locations");
  mount();
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("New location"), "Dry locker{Enter}");
  await waitFor(() =>
    expect(inv.locations(store.state).map((l) => l.name)).toEqual(["Cold locker", "Warm locker", "Dry locker"]),
  );
  expect(screen.getByLabelText("New location")).toHaveValue("");
});

test("deleting a location in use is refused and names the items", async () => {
  await fixture();
  navigate("/settings/locations");
  mount();
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Delete Cold locker" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("In use by Tent 1");
  expect(inv.locations(store.state)).toHaveLength(2);

  await user.click(screen.getByRole("button", { name: "Rename Warm locker" }));
  await user.clear(screen.getByLabelText("New name for Warm locker"));
  await user.type(screen.getByLabelText("New name for Warm locker"), "Dry locker");
  await user.click(screen.getByRole("button", { name: "Save Warm locker" }));
  await waitFor(() => expect(inv.locations(store.state).map((l) => l.name)).toEqual(["Cold locker", "Dry locker"]));
});

test("an Admin adds a category in Settings and it appears (FR-SET-07)", async () => {
  await fixture();
  navigate("/settings/categories");
  mount();
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("New category"), "Camp kitchen{Enter}");
  await waitFor(() => expect(inv.categories(store.state).map((c) => c.name)).toEqual(["Camp kitchen"]));
  expect(screen.getByLabelText("New category")).toHaveValue("");
});

test("Settings refuses a category name with a semicolon, adding or renaming (FR-SET-20)", async () => {
  await fixture();
  await act.createCategory(store, "Camp kitchen");
  navigate("/settings/categories");
  mount();
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("New category"), "Pots; pans{Enter}");
  expect(await screen.findByRole("alert")).toHaveTextContent("semicolon");
  expect(inv.categories(store.state).map((c) => c.name)).toEqual(["Camp kitchen"]);

  await user.click(screen.getByRole("button", { name: "Rename Camp kitchen" }));
  await user.type(screen.getByLabelText("New name for Camp kitchen"), ";");
  await user.click(screen.getByRole("button", { name: "Save Camp kitchen" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("semicolon");
  expect(inv.categories(store.state).map((c) => c.name)).toEqual(["Camp kitchen"]);
});

test("leaving with a refused category name typed cannot Save, so the draft is not lost (FR-SET-20)", async () => {
  await fixture();
  navigate("/settings/categories");
  mount();
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("New category"), "Pots; pans");
  await user.click(screen.getByRole("button", { name: "Back" }));
  const dialog = await screen.findByRole("alertdialog");
  expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled();
  await user.click(within(dialog).getByRole("button", { name: "Keep editing" }));
  expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
});

test("a semicolon error clears when the name is edited (FR-SET-20)", async () => {
  await fixture();
  navigate("/settings/categories");
  mount();
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("New category"), "Pots; pans{Enter}");
  expect(await screen.findByRole("alert")).toBeInTheDocument();
  await user.type(screen.getByLabelText("New category"), "x");
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

test("New category on the item form refuses a semicolon (FR-SET-20)", async () => {
  await fixture();
  navigate("/items/new");
  mount();
  const user = userEvent.setup();
  await openCategories(user);
  await user.click(screen.getByRole("button", { name: "New category…" }));
  await user.type(screen.getByLabelText("New category"), "Pots; pans");
  await user.click(screen.getByRole("button", { name: "Add" }));

  expect(await screen.findByRole("alert")).toHaveTextContent("semicolon");
  expect(inv.categories(store.state)).toEqual([]);
});

test("deleting a category in use asks first and says how many items lose it (FR-SET-12)", async () => {
  const f = await fixture();
  const camp = await act.createCategory(store, "Camp kitchen");
  await act.updateItem(store, f.stove, { category_ids: [camp] });
  navigate("/settings/categories");
  mount();
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Delete Camp kitchen" }));
  expect(screen.getByRole("button", { name: "Really delete Camp kitchen?" })).toHaveTextContent("Remove from 1 item?");
  expect(inv.categories(store.state)).toHaveLength(1);
  await user.click(screen.getByRole("button", { name: "Really delete Camp kitchen?" }));
  await waitFor(() => expect(inv.categories(store.state)).toEqual([]));
});

test("a group name that arrives after the settings page opens fills the form", async () => {
  navigate("/settings/group");
  mount();
  const nameField = screen.getByLabelText("Group name");
  expect(nameField).toHaveValue("");
  expect(screen.getByRole("button", { name: "Save group" })).toBeDisabled();

  await act.setGroup(store, { name: "10th Richmond" });
  await waitFor(() => expect(nameField).toHaveValue("10th Richmond"));
  expect(screen.getByRole("button", { name: "Save group" })).toBeDisabled();

  const user = userEvent.setup();
  await user.type(nameField, " Sea Scouts");
  await user.click(screen.getByRole("button", { name: "Save group" }));
  await waitFor(() => expect(inv.group(store.state).name).toBe("10th Richmond Sea Scouts"));
  expect(await screen.findByText("Saved")).toBeInTheDocument();
  // The group name says whose copy this is, in the tab and under the home-screen icon.
  await waitFor(() => expect(document.title).toBe("10th Richmond Sea Scouts · Gear Tracker"));
});

test("the overdue period is one group setting; blank means never (FR-OUT-14)", async () => {
  navigate("/settings/group");
  mount();
  const user = userEvent.setup();
  const days = screen.getByLabelText("Flag gear out longer than (days)");
  await user.type(days, "30");
  await user.click(screen.getByRole("button", { name: "Save group" }));
  await waitFor(() => expect(inv.group(store.state).overdue_days).toBe(30));
  expect(days).toHaveValue(30);

  await user.clear(days);
  await user.click(screen.getByRole("button", { name: "Save group" }));
  await waitFor(() => expect(inv.group(store.state).overdue_days ?? null).toBeNull());
});

test("an Admin sets the iPhone app link; it must be https, and blank clears it (NFR-DEP-12)", async () => {
  navigate("/settings/group");
  mount();
  const user = userEvent.setup();
  const link = screen.getByLabelText("iPhone app link");
  // What the server refuses, the form refuses, so a save never bounces.
  for (const bad of ["http://apps.example.com/app/id1", "https:apps.example.com/x", "https:/apps.example.com/x"]) {
    await user.clear(link);
    await user.type(link, bad);
    expect(screen.getByRole("alert")).toHaveTextContent("The link must start with https://");
    expect(screen.getByRole("button", { name: "Save group" })).toBeDisabled();
  }

  await user.clear(link);
  await user.type(link, "https://apps.example.com/app/id1");
  await user.click(screen.getByRole("button", { name: "Save group" }));
  await waitFor(() => expect(inv.group(store.state).iphone_app_url).toBe("https://apps.example.com/app/id1"));

  await user.clear(link);
  await user.click(screen.getByRole("button", { name: "Save group" }));
  await waitFor(() => expect(inv.group(store.state).iphone_app_url ?? null).toBeNull());
});

test("/reservations URLs open the events screens (FR-RES-35)", async () => {
  await fixture();
  mount();
  reactAct(() => navigate("/reservations"));
  expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("Events");
  reactAct(() => navigate("/reservations/new"));
  expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("New event");
  reactAct(() => navigate("/reservations/nope/edit"));
  expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("Edit event");
  reactAct(() => navigate("/reservations/nope"));
  expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("Not found");
});

test("the menu reaches every section, users included", async () => {
  await fixture();
  mount();
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Menu" }));
  const sections = [...screen.getByRole("navigation", { name: "Menu" }).querySelectorAll("a, button")];
  expect(sections.map((b) => b.textContent)).toEqual([
    "All items",
    "Events",
    "Reports",
    "Stock check",
    "Users",
    "Settings",
    "Help",
    "Sign out",
  ]);

  await user.click(screen.getByRole("link", { name: "Users" }));
  expect(location.pathname).toBe("/settings/users");

  reactAct(() => navigate("/"));
  await user.click(screen.getByRole("button", { name: "Menu" }));
  await user.click(screen.getByRole("link", { name: "All items" }));
  expect(location.pathname).toBe("/items");
});

test("the menu opens from any screen, and a link from it lands with the menu closed", async () => {
  await fixture();
  navigate("/repairs");
  mount();
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Menu" }));
  await user.click(screen.getByRole("link", { name: "Reports" }));
  expect(location.pathname).toBe("/reports");
  expect(screen.queryByRole("navigation", { name: "Menu" })).not.toBeInTheDocument();
});

test("the menu opens over a draft without asking, and closing it brings the draft back", async () => {
  await fixture();
  navigate("/settings/locations");
  mount();
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("New location"), "Dry locker");
  await user.click(screen.getByRole("button", { name: "Menu" }));
  expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
  expect(screen.getByRole("navigation", { name: "Menu" })).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Close menu" }));
  expect(screen.getByLabelText("New location")).toHaveValue("Dry locker");
});

test.each([
  ["Save", ["Stove", "Tarp", "Tent 1"]],
  ["Discard", ["Stove", "Tent 1"]],
])("a menu link over a new item asks, and %s leaves the form", async (answer, names) => {
  await fixture();
  navigate("/items/new");
  mount();
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Name"), "Tarp");
  await user.click(screen.getByRole("button", { name: "Menu" }));
  await user.click(screen.getByRole("link", { name: "Reports" }));
  expect(location.pathname).toBe("/items/new");
  await user.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: answer }));
  await waitFor(() => expect(location.pathname).toBe("/reports"));
  expect(screen.queryByRole("navigation", { name: "Menu" })).not.toBeInTheDocument();
  expect(screen.queryByLabelText("Name")).not.toBeInTheDocument();
  expect(unsaved.any).toBe(false);
  expect(
    inv
      .items(store.state)
      .map((i) => i.name ?? "")
      .sort((a, b) => a.localeCompare(b)),
  ).toEqual(names);
});

test("Keep editing over the menu leaves the menu open and the draft whole", async () => {
  await fixture();
  navigate("/items/new");
  mount();
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Name"), "Tarp");
  await user.click(screen.getByRole("button", { name: "Menu" }));
  await user.click(screen.getByRole("link", { name: "Reports" }));
  await user.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Keep editing" }));
  expect(screen.getByRole("navigation", { name: "Menu" })).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Close menu" }));
  expect(screen.getByLabelText("Name")).toHaveValue("Tarp");
});

test("signing out from the menu asks before dropping a draft", async () => {
  await fixture();
  await store.pushed(
    store.pending.map((e) => e.id),
    [],
  );
  navigate("/items/new");
  mount();
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Name"), "Tarp");
  await user.click(screen.getByRole("button", { name: "Menu" }));
  await user.click(screen.getByRole("button", { name: "Sign out" }));
  expect(screen.getByRole("alertdialog")).toBeInTheDocument();
  expect(store.meta.token).toBe("t");
});

test("the menu stops the scan camera and keeps a half-typed event", async () => {
  await fixture();
  webCamera(decoder.next);
  navigate("/scan");
  mount();
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Change" }));
  await user.keyboard("Spring camp");
  await user.click(screen.getByRole("button", { name: "Menu" }));
  expect(document.querySelector("video")).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Close menu" }));
  expect(document.querySelector("video")).toBeInTheDocument();
  expect(screen.getByLabelText("Event")).toHaveValue("Spring camp");
});

test("the menu link for the screen on show closes the menu and adds no step back", async () => {
  await fixture();
  navigate("/items");
  mount();
  const user = userEvent.setup();
  const before = depth();
  await user.click(screen.getByRole("button", { name: "Menu" }));
  await user.click(screen.getByRole("link", { name: "All items" }));
  expect(screen.queryByRole("navigation", { name: "Menu" })).not.toBeInTheDocument();
  expect(location.pathname).toBe("/items");
  expect(depth()).toBe(before);
});

test("the title on Home closes the menu", async () => {
  await fixture();
  navigate("/");
  mount();
  const user = userEvent.setup();
  const before = depth();
  await user.click(screen.getByRole("button", { name: "Menu" }));
  await user.click(screen.getByRole("link", { name: "Gear Tracker" }));
  expect(screen.queryByRole("navigation", { name: "Menu" })).not.toBeInTheDocument();
  expect(depth()).toBe(before);
});

test("a category shut during a search on Home is open for the next search, after the search was cleared", async () => {
  const f = await fixture();
  const camp = await act.createCategory(store, "Camp kitchen");
  await act.updateItem(store, f.stove, { category_ids: [camp] });
  navigate("/");
  mount();
  const user = userEvent.setup();
  const search = () => screen.getByLabelText("Search");
  const kitchen = () => screen.getByRole("heading", { name: "Camp kitchen" }).closest("details")!;

  await user.type(search(), "st");
  await user.click(screen.getByRole("heading", { name: "Camp kitchen" }));
  await waitFor(() => expect(kitchen()).not.toHaveAttribute("open"));
  await user.clear(search());
  await user.type(search(), "stove");
  expect(kitchen()).toHaveAttribute("open");
});

test("the Help link on a Help section closes the menu and drops the fragment", async () => {
  await fixture();
  navigate("/help#check-gear-out");
  mount();
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Menu" }));
  await user.click(within(screen.getByRole("navigation", { name: "Menu" })).getByRole("link", { name: "Help" }));
  expect(screen.queryByRole("navigation", { name: "Menu" })).not.toBeInTheDocument();
  expect(location.pathname).toBe("/help");
  expect(location.hash).toBe("");
});

test("a name half typed in an item's actions survives the menu", async () => {
  const f = await fixture();
  await checkOut(store, f.t1);
  navigate(`/items/${f.t1}`);
  mount();
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: /^Send home with/ }));
  const field = () => screen.getByLabelText("Taken home by");
  await user.type(field(), "Sam");
  await user.click(screen.getByRole("button", { name: "Menu" }));
  await user.click(screen.getByRole("button", { name: "Close menu" }));
  expect(field()).toHaveValue("Sam");
});

test("a problem half typed on the scan card survives the menu, which still stops the camera", async () => {
  const f = await fixture();
  await printCodes(store, ["ABCDEFGH23"]);
  await act.bindCode(store, "ABCDEFGH23", f.t1);
  const read = webCamera(decoder.next);
  navigate("/scan");
  mount();
  const user = userEvent.setup();
  await read("ABCDEFGH23");
  await user.click(await screen.findByRole("button", { name: "Report a problem" }));
  await user.type(screen.getByLabelText("Problem"), "zipper broken");
  await user.click(screen.getByRole("button", { name: "Menu" }));
  expect(document.querySelector("video")).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Close menu" }));
  expect(document.querySelector("video")).toBeInTheDocument();
  expect(screen.getByLabelText("Problem")).toHaveValue("zipper broken");
});

test("the menu stops the stock check camera", async () => {
  const f = await fixture();
  await store.setMeta({ stock_check: { location_id: f.cold, seen: [], started_at: T0 } });
  webCamera(decoder.next);
  navigate("/stock-check");
  mount();
  const user = userEvent.setup();
  expect(document.querySelector("video")).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Menu" }));
  expect(document.querySelector("video")).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Close menu" }));
  expect(document.querySelector("video")).toBeInTheDocument();
});

test("the phone header has a house that goes home, on every screen but Home", async () => {
  await fixture();
  navigate("/repairs");
  mount();
  await userEvent.setup().click(screen.getByRole("link", { name: "Home" }));
  expect(location.pathname).toBe("/");
  expect(screen.queryByRole("link", { name: "Home" })).not.toBeInTheDocument();
});

test("the phone header has a search that goes Home with the search box focused, off Home only", async () => {
  await fixture();
  navigate("/repairs");
  mount();
  await userEvent.setup().click(screen.getByRole("button", { name: "Search all gear" }));
  expect(location.pathname).toBe("/");
  expect(screen.getByLabelText("Search")).toHaveFocus();
  expect(screen.queryByRole("button", { name: "Search all gear" })).not.toBeInTheDocument();
});

test("the house and the search ask before dropping an unsaved draft", async () => {
  await fixture();
  navigate("/repairs");
  mount();
  const user = userEvent.setup();
  unsaved.register("draft", {});
  await user.click(screen.getByRole("link", { name: "Home" }));
  expect(location.pathname).toBe("/repairs");
  unsaved.cancel();
  await user.click(screen.getByRole("button", { name: "Search all gear" }));
  expect(location.pathname).toBe("/repairs");
  unsaved.cancel();
  unsaved.unregister("draft");
});

test("the desk header has no search button", async () => {
  await fixture();
  desk();
  navigate("/repairs");
  mount();
  expect(screen.queryByRole("button", { name: "Search all gear" })).not.toBeInTheDocument();
});

test("the title is a link home, on every screen", async () => {
  await fixture();
  navigate("/repairs");
  mount();
  expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("Needs repair");
  await userEvent.setup().click(screen.getByRole("link", { name: "Needs repair" }));
  expect(location.pathname).toBe("/");
});

test("the Locations pages are gone", async () => {
  await fixture();
  navigate("/locations");
  mount();
  expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("Not found");
  expect(screen.getByText("Nothing lives at /locations.")).toBeInTheDocument();
});

test("Sign out in the menu is blocked while records are unsent", async () => {
  // Offline sync leaves fixture()'s creations unsent.
  await fixture();
  mount();
  await userEvent.setup().click(screen.getByRole("button", { name: "Menu" }));
  expect(screen.getByRole("button", { name: "Sign out" })).toBeDisabled();
  expect(screen.getByText("Sign out after your unsent records are sent.")).toBeInTheDocument();
});

const hint = "Scan a code to check gear out, return it, or look it up. Search by name for gear with no sticker.";

test("home is empty until something is asked of it", async () => {
  await fixture();
  mount();
  const user = userEvent.setup();
  expect(screen.getByText(hint)).toBeInTheDocument();
  expect(screen.queryAllByRole("listitem")).toEqual([]);
  // No count, no sync line, no filters: the list is a fold away at /items.
  expect(screen.queryByText("2 items")).not.toBeInTheDocument();
  expect(screen.queryByText("Filters")).not.toBeInTheDocument();

  await user.type(screen.getByLabelText("Search"), "tent");
  expect(rows()).toEqual(["Tent 1Cold locker / shelf 4"]);
  expect(location.pathname + location.search).toBe("/?q=tent");

  await user.clear(screen.getByLabelText("Search"));
  expect(screen.getByText(hint)).toBeInTheDocument();
});

test("the search box sits in main, and the menu takes over the screen while open", async () => {
  await fixture();
  mount();
  const user = userEvent.setup();
  expect(within(screen.getByRole("main")).getByLabelText("Search")).toBeInTheDocument();

  await user.click(screen.getByRole("button", { name: "Menu" }));
  const menu = within(screen.getByRole("navigation", { name: "Menu" }));
  expect(menu.getByRole("link", { name: "All items" })).toBeInTheDocument();
  expect(menu.getByRole("link", { name: "Reports" })).toBeInTheDocument();
  expect(menu.getByRole("link", { name: "Settings" })).toBeInTheDocument();
  expect(menu.getByRole("link", { name: "Help" })).toBeInTheDocument();
  expect(menu.getByRole("button", { name: "Sign out" })).toBeInTheDocument();
  // The test DOM loads no stylesheet, so the class that hides the body stands for it.
  expect(screen.getByRole("main")).toHaveClass("behind-menu");

  await user.click(screen.getByRole("button", { name: "Close menu" }));
  expect(screen.getByRole("main")).not.toHaveClass("behind-menu");
  expect(screen.getByRole("link", { name: "Scan" })).toBeInTheDocument();
});

test("the phone's /items is the whole list, counted and filtered", async () => {
  await fixture();
  navigate("/items");
  mount();
  expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("Inventory");
  expect(screen.getByText("2 items")).toBeInTheDocument();
  expect(screen.getByText("Filters")).toBeInTheDocument();
  expect(rows()).toEqual(["StoveWarm locker", "Tent 1Cold locker / shelf 4"]);

  await userEvent.setup().click(screen.getByRole("button", { name: "Back" }));
  expect(location.pathname).toBe("/");
});

test("the phone list heads its rows by category once one exists, uncategorised last (FR-SET-07)", async () => {
  const f = await fixture();
  navigate("/items");
  mount();
  expect(screen.queryAllByRole("heading", { level: 2 })).toEqual([]);
  expect(rows()).toEqual(["StoveWarm locker", "Tent 1Cold locker / shelf 4"]);

  const camp = await act.createCategory(store, "Camp kitchen");
  await act.updateItem(store, f.stove, { category_ids: [camp] });
  await waitFor(() =>
    expect(screen.getAllByRole("heading", { level: 2 }).map((h) => h.textContent)).toEqual([
      "Camp kitchen",
      "No category",
    ]),
  );
  expect(rows()).toEqual(["StoveWarm locker", "Tent 1Cold locker / shelf 4"]);
  expect(
    screen.getAllByRole("heading", { level: 2 }).map((h) => (h.closest("details") as HTMLDetailsElement).open),
  ).toEqual([true, true]);
});

test("a category heading folds its rows away (FR-SET-07)", async () => {
  const f = await fixture();
  const camp = await act.createCategory(store, "Camp kitchen");
  await act.updateItem(store, f.stove, { category_ids: [camp] });
  navigate("/items");
  mount();

  const heading = await screen.findByRole("heading", { name: "Camp kitchen" });
  const fold = heading.closest("details") as HTMLDetailsElement;
  expect(fold.open).toBe(true);

  await userEvent.setup().click(heading);
  expect(fold.open).toBe(false);
});

test("a category folded on the phone's list stays folded on Back, and a search opens it", async () => {
  const f = await fixture();
  const camp = await act.createCategory(store, "Camp kitchen");
  await act.updateItem(store, f.stove, { category_ids: [camp] });
  navigate("/items");
  mount();
  const user = userEvent.setup();
  const fold = async (name: string) =>
    (await screen.findByRole("heading", { name })).closest("details") as HTMLDetailsElement;

  await user.click(await screen.findByRole("heading", { name: "Camp kitchen" }));
  await waitFor(async () => expect((await fold("Camp kitchen")).open).toBe(false));
  await user.click(screen.getByRole("link", { name: /Tent 1/ }));
  expect(location.pathname).toBe(`/items/${f.t1}`);

  await user.click(screen.getByRole("button", { name: "Back" }));
  expect(location.pathname).toBe("/items");
  expect((await fold("Camp kitchen")).open).toBe(false);
  expect((await fold("No category")).open).toBe(true);

  await user.type(screen.getByLabelText("Search"), "s");
  await waitFor(async () => expect((await fold("Camp kitchen")).open).toBe(true));
});

test("a category folded in Home's search results stays folded on Back", async () => {
  const f = await fixture();
  const camp = await act.createCategory(store, "Camp kitchen");
  await act.updateItem(store, f.stove, { category_ids: [camp] });
  mount();
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Search"), "s");
  await user.click(await screen.findByRole("heading", { name: "Camp kitchen" }));
  const fold = () => screen.getByRole("heading", { name: "Camp kitchen" }).closest("details") as HTMLDetailsElement;
  await waitFor(() => expect(fold().open).toBe(false));
  await user.click(screen.getByRole("link", { name: /Stove/ }));
  await user.click(screen.getByRole("button", { name: "Back" }));
  expect(fold().open).toBe(false);
});

test("a search on Home shows the count, the filters and the list, and keeps the box focused (FR-INV-85)", async () => {
  await fixture();
  mount();
  const user = userEvent.setup();
  const box = screen.getByLabelText("Search");
  await user.type(box, "tent");
  expect(screen.getByLabelText("Search")).toBe(box);
  expect(box).toHaveFocus();
  expect(screen.getByText("1 item")).toBeInTheDocument();
  expect(screen.getByText("Filters")).toBeInTheDocument();
  expect(rows()).toEqual(["Tent 1Cold locker / shelf 4"]);
  expect(screen.queryByText(hint)).not.toBeInTheDocument();
});

test("a search box holding only a space leaves Home idle (FR-INV-85)", async () => {
  await fixture();
  mount();
  await userEvent.setup().type(screen.getByLabelText("Search"), " ");
  expect(screen.getByText(hint)).toBeInTheDocument();
  expect(screen.queryByText("Filters")).not.toBeInTheDocument();
});

test("Show retired alone on Home keeps the Filters to untick it, not the list (FR-INV-85)", async () => {
  await fixture();
  navigate("/?retired=1");
  mount();
  const user = userEvent.setup();
  expect(screen.getByText(hint)).toBeInTheDocument();
  expect(screen.queryAllByRole("listitem")).toEqual([]);
  await user.click(screen.getByText("Filters (1)"));
  await user.click(screen.getByLabelText("Show retired"));
  expect(location.pathname + location.search).toBe("/");
  expect(screen.queryByText(/^Filters/)).not.toBeInTheDocument();
});

test("Home keeps its filters in the URL, and back brings them back (FR-INV-85)", async () => {
  const f = await fixture();
  mount();
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Search"), "tent");
  await user.click(screen.getByText("Filters"));
  await user.selectOptions(screen.getByLabelText("Location"), f.cold);
  const url = `/?q=tent&location=${f.cold}`;
  expect(location.pathname + location.search).toBe(url);
  await user.click(screen.getByRole("link", { name: /Tent 1/ }));
  expect(location.pathname).toBe(`/items/${f.t1}`);
  await user.click(screen.getByRole("button", { name: "Back" }));
  expect(location.pathname + location.search).toBe(url);
  expect(screen.getByLabelText("Location")).toHaveValue(f.cold);
  expect(screen.getByText("Filters (1)")).toBeInTheDocument();
  expect(rows()).toEqual(["Tent 1Cold locker / shelf 4"]);
});

test("a filter set on Home keeps the list up once the text is cleared (FR-INV-85)", async () => {
  const f = await fixture();
  mount();
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Search"), "tent");
  await user.click(screen.getByText("Filters"));
  await user.selectOptions(screen.getByLabelText("Location"), f.cold);
  await user.clear(screen.getByLabelText("Search"));
  expect(location.pathname + location.search).toBe(`/?location=${f.cold}`);
  expect(rows()).toEqual(["Tent 1Cold locker / shelf 4"]);
  expect(screen.getByText("1 item")).toBeInTheDocument();
  expect(screen.queryByText(hint)).not.toBeInTheDocument();

  await user.selectOptions(screen.getByLabelText("Location"), "Any");
  expect(location.pathname + location.search).toBe("/");
  expect(screen.getByText(hint)).toBeInTheDocument();
  expect(screen.queryByText("Filters")).toBeNull();
});

test("a Needs filter on Home lists the matching units under their generic (FR-INV-85)", async () => {
  const f = await fixture();
  const tarps = await act.createGeneric(store, { name: "Tarp", home_location_id: f.cold });
  const coded = await act.addUnit(store, tarps);
  const bare = await act.addUnit(store, tarps);
  await act.bindCode(store, "ABCDEFGH23", coded);
  navigate("/?q=tarp&needs=code");
  mount();
  const user = userEvent.setup();
  expect(screen.getByRole("link", { name: /^Tarp #2/ })).toBeInTheDocument();
  expect(screen.queryByRole("link", { name: /^Tarp #1/ })).not.toBeInTheDocument();
  await user.click(screen.getByRole("link", { name: /^Tarp #2/ }));
  expect(location.pathname).toBe(`/items/${bare}`);
});

test("a filter opens the folded categories on the phone's list", async () => {
  const f = await fixture();
  const camp = await act.createCategory(store, "Camp kitchen");
  await act.updateItem(store, f.stove, { category_ids: [camp] });
  navigate("/items");
  mount();
  const user = userEvent.setup();
  await user.click(await screen.findByRole("heading", { name: "Camp kitchen" }));
  const fold = () => screen.getByRole("heading", { name: "Camp kitchen" }).closest("details") as HTMLDetailsElement;
  await waitFor(() => expect(fold().open).toBe(false));
  navigate(`/items?category=${camp}`, true);
  await waitFor(() => expect(fold().open).toBe(true));
});

test("the Category filter and field appear only once a category exists, and the filter narrows the list (FR-SET-07)", async () => {
  const f = await fixture();
  navigate("/items");
  mount();
  const user = userEvent.setup();
  await user.click(screen.getByText("Filters"));
  expect(screen.queryByLabelText("Category")).not.toBeInTheDocument();

  const camp = await act.createCategory(store, "Camp kitchen");
  await act.updateItem(store, f.stove, { category_ids: [camp] });
  await waitFor(() => expect(screen.getByLabelText("Category")).toBeInTheDocument());
  await user.selectOptions(screen.getByLabelText("Category"), camp);
  expect(rows()).toEqual(["StoveWarm locker"]);
});

test("Needs > QR code narrows the phone list and stays in the URL (FR-INV-51)", async () => {
  const f = await fixture();
  await act.bindCode(store, "ABCDEFGH23", f.t1);
  navigate("/items");
  mount();
  const user = userEvent.setup();
  await user.click(screen.getByText("Filters"));
  await user.selectOptions(screen.getByLabelText("Needs"), "code");
  expect(screen.getByText("Filters (1)")).toBeInTheDocument();
  expect(location.search).toContain("needs=code");
  expect(rows().join("|")).not.toContain("Tent 1");
  expect(rows().join("|")).toContain("Stove");
});

test("Needs lists the units that match under their generic, and a tap opens one (FR-INV-51)", async () => {
  const f = await fixture();
  const tarps = await act.createGeneric(store, { name: "Tarp", home_location_id: f.cold });
  const coded = await act.addUnit(store, tarps);
  const bare = await act.addUnit(store, tarps);
  await act.bindCode(store, "ABCDEFGH23", coded);
  navigate("/items?needs=code");
  mount();
  const user = userEvent.setup();
  expect(screen.getByRole("link", { name: /^Tarp #2/ })).toBeInTheDocument();
  expect(screen.queryByRole("link", { name: /^Tarp #1/ })).not.toBeInTheDocument();
  await user.click(screen.getByRole("link", { name: /^Tarp #2/ }));
  expect(location.pathname).toBe(`/items/${bare}`);
});

test("a User has no Users link", async () => {
  await store.setMeta({ user: { id: "u2", name: "Bob", role: "user", active: true } });
  await fixture();
  mount();
  await userEvent.setup().click(screen.getByRole("button", { name: "Menu" }));
  const sections = [...screen.getByRole("navigation", { name: "Menu" }).querySelectorAll("a, button")];
  expect(sections.map((b) => b.textContent)).not.toContain("Users");
});

test("settings are for admins; others see their account only", async () => {
  await store.setMeta({ user: { id: "u2", name: "Bob", role: "user", active: true } });
  navigate("/settings");
  mount();
  expect(screen.getByText("Signed in as Bob")).toBeInTheDocument();
  expect(screen.queryByText("Locations")).not.toBeInTheDocument();
});

test("printing posts the sheet count with the bearer token, under the app's base, and opens the PDF", async () => {
  // The sheet is answered; sync, which shares the API, finds no server as usual.
  const calls: { url: string; init: RequestInit }[] = [];
  const recording: typeof fetch = async (input, init) => {
    if (!String(input).includes("/codes/sheets")) return offline();
    calls.push({ url: String(input), init: init! });
    return new Response(new Blob(["%PDF"], { type: "application/pdf" }), { status: 200 });
  };
  const opened: string[] = [];
  URL.createObjectURL = () => "blob:codes";
  URL.revokeObjectURL = () => {};
  window.open = ((url: string) => {
    opened.push(url);
    return null;
  }) as typeof window.open;

  navigate("/settings/codes");
  mount(recording, "/gear");
  const user = userEvent.setup();
  await user.clear(screen.getByLabelText("Sheets"));
  await user.type(screen.getByLabelText("Sheets"), "3");
  await user.click(within(screen.getByRole("main")).getByRole("button", { name: "Print QR codes" }));

  expect(await screen.findByRole("link", { name: "Download codes.pdf" })).toHaveAttribute("href", "blob:codes");
  expect(opened).toEqual(["blob:codes"]);
  expect(calls).toHaveLength(1);
  expect(calls[0]!.url).toBe("/gear/codes/sheets");
  expect(calls[0]!.init.method).toBe("POST");
  expect(calls[0]!.init.headers).toMatchObject({ Authorization: "Bearer t", "Content-Type": "application/json" });
  expect(JSON.parse(String(calls[0]!.init.body))).toEqual({ sheets: 3, layout: "standard" });
});

test("choosing cut-and-laminate cards sends the layout", async () => {
  const bodies: unknown[] = [];
  const recording: typeof fetch = async (input, init) => {
    if (!String(input).includes("/codes/sheets")) return offline();
    bodies.push(JSON.parse(String(init!.body)));
    return new Response(new Blob(["%PDF"], { type: "application/pdf" }), { status: 200 });
  };
  URL.createObjectURL = () => "blob:codes";
  URL.revokeObjectURL = () => {};
  window.open = (() => null) as typeof window.open;
  navigate("/settings/codes");
  mount(recording);
  const user = userEvent.setup();
  await user.selectOptions(screen.getByLabelText("Labels"), "12 per sheet, cut and laminate");
  await user.click(within(screen.getByRole("main")).getByRole("button", { name: "Print QR codes" }));
  expect(await screen.findByRole("link", { name: "Download codes.pdf" })).toBeInTheDocument();
  expect(bodies).toEqual([{ sheets: 1, layout: "cards" }]);
});

test("a refused print shows the server's message", async () => {
  const refusing: typeof fetch = async (input) =>
    String(input).includes("/codes/sheets")
      ? new Response(JSON.stringify({ error: "forbidden", message: "admins only" }), { status: 403 })
      : offline();
  navigate("/settings/codes");
  mount(refusing);
  await userEvent.setup().click(within(screen.getByRole("main")).getByRole("button", { name: "Print QR codes" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("admins only");
});

test("Help opened cold goes home on back, not to Settings (NFR-USE-11)", async () => {
  navigate("/help");
  mount();
  expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("Help");
  await userEvent.setup().click(screen.getByRole("button", { name: "Back" }));
  expect(location.pathname).toBe("/");
});

test("the guide is the compiled markdown, one tab per guide, with grouped contents that reach each task", async () => {
  navigate("/help");
  mount();
  // One tab per section, in the order the build lists them; the first is open.
  const tabs = screen.getAllByRole("tab").map((t) => t.textContent);
  expect(tabs).toEqual(["Scouters", "Quartermaster"]);
  expect(screen.getByRole("tab", { name: "Scouters" })).toHaveAttribute("aria-selected", "true");
  // The first group, its first task, and the nested contents link that jumps to it.
  expect(screen.getAllByRole("heading", { level: 3 })[0]).toHaveTextContent("Every visit");
  expect(screen.getAllByRole("heading", { level: 4 })[0]).toHaveTextContent("Check gear out");
  const contents = within(screen.getByRole("navigation", { name: "Scouters contents" }));
  const group = contents.getByRole("link", { name: "Every visit" }).closest("li")!;
  expect(within(group).getByRole("link", { name: "Check gear out" })).toHaveAttribute("href", "#check-gear-out");

  // Another tab shows only its guide, and the choice lives in the URL.
  await userEvent.setup().click(screen.getByRole("tab", { name: "Quartermaster" }));
  expect(location.search).toBe("?guide=quartermaster");
  expect(screen.getByRole("tabpanel", { name: "Quartermaster" })).toBeInTheDocument();
  expect(screen.queryByRole("navigation", { name: "Scouters contents" })).not.toBeInTheDocument();
});

// --- Back follows the way in ------------------------------------------------

test("the list keeps its search in the URL, and back brings the list back as it was", async () => {
  const f = await fixture();
  mount();
  const user = userEvent.setup();

  await user.type(screen.getByLabelText("Search"), "tent");
  expect(location.pathname + location.search).toBe("/?q=tent");
  expect(rows()).toEqual(["Tent 1Cold locker / shelf 4"]);

  await user.click(screen.getByRole("link", { name: /Tent 1/ }));
  expect(location.pathname).toBe(`/items/${f.t1}`);

  // One step back, whatever was typed to get here.
  await user.click(screen.getByRole("button", { name: "Back" }));
  expect(location.pathname + location.search).toBe("/?q=tent");
  expect(screen.getByLabelText("Search")).toHaveValue("tent");
});

test("back from an item returns to the list it was opened from", async () => {
  const f = await fixture();
  navigate("/items");
  mount();
  const user = userEvent.setup();
  await user.click(screen.getByRole("link", { name: /Tent 1/ }));
  expect(location.pathname).toBe(`/items/${f.t1}`);

  await user.click(screen.getByRole("button", { name: "Back" }));
  expect(location.pathname).toBe("/items");
  expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("Inventory");
});

test("back from an item returns to the what-is-out report", async () => {
  const f = await fixture();
  await checkOut(store, f.t1, { event: "Spring camp" });
  navigate("/out");
  mount();
  const user = userEvent.setup();
  await user.click(screen.getByRole("link", { name: /Tent 1/ }));
  expect(location.pathname).toBe(`/items/${f.t1}`);

  await user.click(screen.getByRole("button", { name: "Back" }));
  expect(location.pathname).toBe("/out");
  expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("What is out");
});

test("the scanner walk: an unassigned code, a new item, and back to where it started", async () => {
  await fixture();
  await printCodes(store, ["ABCDEFGH23"]);
  const read = webCamera(decoder.next);
  mount();
  const user = userEvent.setup();

  await user.click(screen.getByRole("link", { name: "Scan" }));
  await read("ABCDEFGH23");
  await waitFor(() => expect(location.pathname).toBe("/g/ABCDEFGH23"));

  // The code screen is a junction, so it steps aside for the form.
  await user.click(await screen.findByRole("link", { name: "Create a new item" }));
  expect(location.pathname + location.search).toBe("/items/new?code=ABCDEFGH23");

  await user.type(screen.getByLabelText("Name"), "Tarp");
  await user.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(location.pathname).toBe("/scan"));

  // And one step back from the scanner is home, not the code screen again.
  await user.click(screen.getByRole("button", { name: "Back" }));
  expect(location.pathname).toBe("/");
  expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("Gear Tracker");
});

test("a replacement sticker: back from the item goes home, not through the scanner", async () => {
  const f = await fixture();
  await printCodes(store, ["ABCDEFGH23"]);
  const read = webCamera(decoder.next);
  mount();
  const user = userEvent.setup();

  await user.type(screen.getByLabelText("Search"), "Tent 1");
  await user.click(screen.getByRole("link", { name: /Tent 1/ }));
  const atItem = depth();
  await user.click(screen.getByRole("link", { name: "Add QR code" }));
  expect(location.pathname + location.search).toBe(`/scan?for=${f.t1}`);

  await read("ABCDEFGH23");
  await waitFor(() => expect(location.pathname).toBe(`/items/${f.t1}`));
  expect(inv.currentCode(store.state, f.t1)?.id).toBe("ABCDEFGH23");
  expect(depth()).toBe(atItem);

  await user.click(screen.getByRole("button", { name: "Back" }));
  expect(location.pathname).toBe("/");
});

test("adding a QR code to a new unit: back shows the unit once, with its code, then the generic", async () => {
  await fixture();
  const tents = await act.createGeneric(store, { name: "Dome tent" });
  await printCodes(store, ["ABCDEFGH23"]);
  const read = webCamera(decoder.next);
  navigate(`/items/${tents}`);
  mount();
  const user = userEvent.setup();

  await user.click(screen.getByRole("button", { name: "Add a unit" }));
  await waitFor(() => expect(location.pathname).not.toBe(`/items/${tents}`));
  const unit = location.pathname;
  await user.click(screen.getByRole("link", { name: "Add QR code" }));
  await read("ABCDEFGH23");
  await waitFor(() => expect(location.pathname).toBe(unit));
  // The page behind is drawn from the store, so it already shows the new code.
  expect(screen.getByText("QR codes").nextElementSibling).toHaveTextContent("1");

  await user.click(screen.getByRole("button", { name: "Back" }));
  expect(location.pathname).toBe(`/items/${tents}`);
});

test("saving an edited event goes back to the event page, once", async () => {
  await fixture();
  const fall = await res.createReservation(store, {
    event: "Fall Camp",
    starts: "2026-10-03",
    ends: "2026-10-04",
    items: [],
    generics: [],
  });
  navigate("/events");
  navigate(`/events/${fall}`);
  mount();
  const user = userEvent.setup();

  await user.click(screen.getByRole("link", { name: "Edit" }));
  expect(location.pathname).toBe(`/events/${fall}/edit`);
  await user.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(location.pathname).toBe(`/events/${fall}`));
  await user.click(screen.getByRole("button", { name: "Back" }));
  expect(location.pathname).toBe("/events");
});

const fallCamp = (extra: object = {}) =>
  res.createReservation(store, {
    event: "Fall Camp",
    starts: "2026-10-03",
    ends: "2026-10-04",
    items: [],
    generics: [],
    ...extra,
  });

test("Cancel on the edit form goes back to the event page, once", async () => {
  await fixture();
  const fall = await fallCamp();
  navigate("/events");
  navigate(`/events/${fall}`);
  mount();
  const user = userEvent.setup();

  await user.click(screen.getByRole("link", { name: "Edit" }));
  await user.click(screen.getByRole("button", { name: "Cancel" }));
  expect(location.pathname).toBe(`/events/${fall}`);
  await user.click(screen.getByRole("button", { name: "Back" }));
  expect(location.pathname).toBe("/events");
});

test("Cancel on the edit form, then Save in the dialog, lands on the event page, and Back goes on", async () => {
  await fixture();
  const fall = await fallCamp();
  navigate("/events");
  navigate(`/events/${fall}`);
  mount();
  const user = userEvent.setup();

  await user.click(screen.getByRole("link", { name: "Edit" }));
  await user.clear(screen.getByLabelText("Event"));
  await user.type(screen.getByLabelText("Event"), "Winter Camp");
  await user.click(screen.getByRole("button", { name: "Cancel" }));
  await user.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Save" }));
  await waitFor(() => expect(location.pathname).toBe(`/events/${fall}`));
  expect(await screen.findByText("Winter Camp")).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Back" }));
  expect(location.pathname).toBe("/events");
});
