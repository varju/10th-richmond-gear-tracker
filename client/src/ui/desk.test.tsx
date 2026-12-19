import { act as reactAct, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { IDBFactory } from "fake-indexeddb";
import { beforeEach, expect, test, vi } from "vitest";
import { App } from "../App";
import * as act from "../lib/actions";
import { createApi, type ServerEvent } from "../lib/api";
import { DAY_MS } from "../lib/clock";
import { openDb } from "../lib/db";
import * as mv from "../lib/movement";
import { checkOut } from "../lib/movement";
import * as rep from "../lib/repairs";
import { createReservation, todayIso } from "../lib/reservations";
import { back, BASE, navigate } from "../lib/router";
import { Store } from "../lib/store";
import { localDate } from "../lib/time";
import { desk, PHONE, setWidth } from "./widthTestKit";

// The desk layout (NFR-USE-10): a sidebar, a home that opens on exceptions,
// and the inventory as a table. The phone layout is the same components at a
// phone width, and must not change.
const T0 = 1_756_684_800_000;
let store: Store;
let clock: number;

const offline = async (): Promise<Response> => {
  throw new TypeError("Failed to fetch");
};

beforeEach(async () => {
  clock = T0;
  navigate("/");
  store = await Store.open(await openDb("desk", new IDBFactory()), () => clock++);
  await store.setMeta({ token: "t", user: { id: "u1", name: "Alice", role: "admin", active: true }, cursor: 1 });
  desk();
});

async function fixture() {
  const cold = await act.createLocation(store, "Cold locker");
  const tent = await act.createItem(store, { name: "Tent 1", home_location_id: cold, sub_location: "shelf 4" });
  const stove = await act.createItem(store, { name: "Stove", home_location_id: cold });
  const tarp = await act.createGeneric(store, { name: "3x3 tarp", home_location_id: cold });
  const first = await act.addUnit(store, tarp);
  await act.addUnit(store, tarp);
  return { cold, tent, stove, tarp, first };
}

/** Users arrive from the server like everything else; the report names the holder from state. */
function joined(id: string, name: string): ServerEvent {
  return {
    id: `0100000000000000000000user${id}`.slice(-26),
    entity_type: "user",
    entity_id: id,
    type: "created",
    actor_id: "server",
    device_id: "server",
    device_seq: 1,
    occurred_at: T0,
    clock_offset: 0,
    effective_at: T0,
    received_at: T0,
    seq: 1,
    payload: { name, role: "admin", active: true },
  };
}

function found(id: string, note: string, item_id: string): ServerEvent {
  return {
    id,
    entity_type: "found_report",
    entity_id: id,
    type: "created",
    actor_id: "public",
    device_id: "server",
    device_seq: 1,
    occurred_at: T0,
    clock_offset: 0,
    effective_at: T0,
    received_at: T0,
    seq: 1,
    payload: { code: "BBBBBBBBBB", item_id, note, contact: "" },
  };
}

const mount = (now = T0) =>
  render(<App store={store} api={createApi({ fetch: offline, token: () => store.meta.token })} now={() => now} />);

const sidebar = () => [...screen.getByRole("navigation", { name: "Sections" }).querySelectorAll("a, button")];
const cells = (row: HTMLElement) =>
  within(row)
    .getAllByRole("cell")
    .map((c) => c.textContent);

test("the sidebar carries every section, no counts", async () => {
  await fixture();
  mount();
  expect(sidebar().map((b) => b.textContent)).toEqual([
    "Home",
    "All items",
    "Events",
    "What is out",
    "Needs repair",
    "Stock check",
    "Users",
    "Settings",
    "Help",
    "Sign out",
  ]);

  await userEvent.setup().click(screen.getByRole("link", { name: "All items" }));
  expect(location.pathname).toBe("/items");
  // Every desk screen keeps the sections beside it.
  expect(sidebar()).not.toHaveLength(0);
});

test("alerts join the sidebar only when something is wrong", async () => {
  const f = await fixture();
  mount();
  expect(sidebar().map((b) => b.textContent)).not.toContain("Found gear · 1");

  await store.receive([found("01000000000000000000000001", "by the gate", f.tent)], 2);
  expect(sidebar().map((b) => b.textContent)[0]).toBe("Found gear · 1");
});

test("the desk home opens on what needs a person, then what is out", async () => {
  const f = await fixture();
  await rep.raiseTicket(store, f.stove, "handle bent");
  await checkOut(store, f.tent, { event: "Spring camp" });
  await store.receive([joined("u1", "Alice"), found("01000000000000000000000001", "by the gate", f.tent)], 2);
  mount();

  expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("Gear Tracker");
  const attention = within(screen.getByRole("list", { name: "Needs attention" })).getAllByRole("link");
  expect(attention.map((b) => b.textContent)).toEqual([
    "Found gear · 1",
    "Needs repair · 1",
    // Nothing is overdue: the group has set no period (FR-OUT-14).
    `Unsent records · ${store.pending.length}`,
  ]);

  // What is out, inline, with the holder and the event (FR-RPT-01).
  const rows = within(screen.getByRole("table")).getAllByRole("row");
  expect(
    within(rows[0]!)
      .getAllByRole("columnheader")
      .map((h) => h.textContent),
  ).toEqual(["Item", "Holder", "Event", "Out"]);
  expect(cells(rows[1]!)).toEqual(["Tent 1", "Alice", "Spring camp", "today"]);
});

test("the unsent records entry opens the unsent page", async () => {
  await fixture();
  mount();
  await userEvent.setup().click(screen.getByRole("link", { name: /^Unsent records · / }));
  expect(location.pathname).toBe(`${BASE}/settings/unsent`);
});

test("with nothing wrong the desk home says so", async () => {
  await fixture();
  await store.setMeta({ cursor: 1 });
  // Pretend this device has sent everything it has.
  await store.receive([], 1);
  mount();
  expect(screen.getByText("Nothing is out.")).toBeInTheDocument();
  expect(screen.getByText(/Nothing in the next \d+ days/)).toBeInTheDocument();
});

test("gear out past the group's period is counted as overdue (FR-OUT-14)", async () => {
  const f = await fixture();
  await act.setGroup(store, { overdue_days: 1 });
  await checkOut(store, f.tent);
  // A minute past a whole day, because the check-out is a moment after T0.
  mount(T0 + DAY_MS + 60_000);
  expect(screen.getByRole("link", { name: "Overdue · 1" })).toBeInTheDocument();
  expect(within(screen.getByRole("table")).getByText("1 day")).toBeInTheDocument();
});

test("a reservation in the next few weeks is coming up", async () => {
  await fixture();
  const soon = localDate(T0 + 7 * DAY_MS);
  await createReservation(store, { event: "Spring camp", starts: soon, ends: soon, items: [], generics: [] });
  await createReservation(store, {
    event: "Summer camp",
    starts: localDate(T0 + 200 * DAY_MS),
    ends: localDate(T0 + 201 * DAY_MS),
    items: [],
    generics: [],
  });
  mount();
  expect(screen.getByRole("link", { name: /Spring camp/ })).toBeInTheDocument();
  expect(screen.queryByRole("link", { name: /Summer camp/ })).not.toBeInTheDocument();
  expect(todayIso(T0)).toBe(localDate(T0));
});

test("the inventory is a table, sortable, a generic's units folded under it", async () => {
  await fixture();
  navigate("/items");
  mount();
  const user = userEvent.setup();

  // The name is the first link in a row.
  const names = () =>
    within(screen.getByRole("table"))
      .getAllByRole("row")
      .slice(1)
      .map((r) => within(r).getAllByRole("link")[0]!.textContent);
  // A generic's units stay shut until its arrow is clicked (FR-INV-25).
  expect(names()).toEqual(["3x3 tarp", "Stove", "Tent 1"]);
  const fold = screen.getByRole("button", { name: "Units of 3x3 tarp" });
  expect(fold).toHaveAttribute("aria-expanded", "false");
  await user.click(fold);
  expect(fold).toHaveAttribute("aria-expanded", "true");
  expect(names()).toEqual(["3x3 tarp", "3x3 tarp #1", "3x3 tarp #2", "Stove", "Tent 1"]);

  // The same header again turns the sort around.
  await user.click(screen.getByRole("button", { name: /^Name/ }));
  expect(names()).toEqual(["Tent 1", "Stove", "3x3 tarp", "3x3 tarp #1", "3x3 tarp #2"]);
  expect(screen.getByRole("columnheader", { name: /Name/ })).toHaveAttribute("aria-sort", "descending");

  await user.click(within(screen.getByRole("table")).getByRole("button", { name: /^Home/ }));
  expect(screen.getByRole("columnheader", { name: /Home/ })).toHaveAttribute("aria-sort", "ascending");
});

test("sorted by name, the table lists name matches above description matches (FR-INV-81)", async () => {
  const f = await fixture();
  await act.updateItem(store, f.stove, { description: "Spare tent pegs" });
  navigate("/items?q=tent");
  mount();
  const user = userEvent.setup();
  const names = () =>
    within(screen.getByRole("table"))
      .getAllByRole("row")
      .slice(1)
      .map((r) => within(r).getAllByRole("link")[0]!.textContent);
  expect(names()).toEqual(["Tent 1", "Stove"]);
  await user.click(screen.getByRole("button", { name: /^Name/ }));
  expect(names()).toEqual(["Tent 1", "Stove"]);
});

test("a Category column appears once one exists, and sorts (FR-SET-07)", async () => {
  const f = await fixture();
  const camp = await act.createCategory(store, "Camp kitchen");
  const shelter = await act.createCategory(store, "Shelter");
  await act.updateItem(store, f.stove, { category_ids: [camp] });
  await act.updateItem(store, f.tent, { category_ids: [shelter] });
  navigate("/items");
  mount();
  const user = userEvent.setup();

  expect(screen.getByRole("columnheader", { name: /^Category/ })).toBeInTheDocument();
  const category = (rowName: string) => {
    const row = within(screen.getByRole("table"))
      .getAllByRole("row")
      .find((r) => within(r).queryByRole("link", { name: rowName }));
    return cells(row!)[3];
  };
  expect(category("Stove")).toBe("Camp kitchen");
  expect(category("Tent 1")).toBe("Shelter");
  expect(category("3x3 tarp")).toBe("");

  await user.click(screen.getByRole("button", { name: /^Category/ }));
  await user.click(screen.getByRole("button", { name: "Units of 3x3 tarp" }));
  const names = () =>
    within(screen.getByRole("table"))
      .getAllByRole("row")
      .slice(1)
      .map((r) => within(r).getAllByRole("link")[0]!.textContent);
  // Ascending: the uncategorised generic and its units sort first, then by category name.
  expect(names()).toEqual(["3x3 tarp", "3x3 tarp #1", "3x3 tarp #2", "Stove", "Tent 1"]);
});

test("a generic shows its units as in and out under Status", async () => {
  const f = await fixture();
  await checkOut(store, f.first, { event: "Fall Camp" });
  navigate("/items");
  mount();
  const row = within(screen.getByRole("table"))
    .getAllByRole("row")
    .find((r) => within(r).queryByRole("link", { name: "3x3 tarp" }))!;
  expect(within(row).getByText("1 in · 1 out")).toBeInTheDocument();
});

test("a pool shows its missing count and a Missing flag only when it has some", async () => {
  const f = await fixture();
  const bowls = await act.createPool(store, { name: "Bowls", home_location_id: f.cold }, 10);
  await checkOut(store, f.first, { event: "Fall Camp" });
  await mv.checkOutPool(store, bowls, { count: 3 });
  navigate("/items");
  mount();
  const rowOf = () =>
    within(screen.getByRole("table"))
      .getAllByRole("row")
      .find((r) => within(r).queryByRole("link", { name: "Bowls" }))!;
  expect(within(rowOf()).getByText("7 in · 3 out")).toBeInTheDocument();
  expect(within(rowOf()).queryByText("Missing")).not.toBeInTheDocument();

  await reactAct(async () => {
    await mv.markPoolMissing(store, bowls, { count: 1 });
  });
  expect(within(rowOf()).getByText("7 in · 2 out · 1 missing")).toBeInTheDocument();
  expect(within(rowOf()).getByText("Missing")).toBeInTheDocument();

  const user = userEvent.setup();
  await user.selectOptions(screen.getByLabelText("Status"), "missing");
  expect(within(screen.getByRole("table")).queryByRole("link", { name: "3x3 tarp" })).not.toBeInTheDocument();
  expect(within(screen.getByRole("table")).getByRole("link", { name: "Bowls" })).toBeInTheDocument();
});

test("the table narrows by search and by filter", async () => {
  await fixture();
  navigate("/items");
  mount();
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Search"), "stove");
  expect(screen.getByText("1 row")).toBeInTheDocument();

  await user.clear(screen.getByLabelText("Search"));
  await user.selectOptions(screen.getByLabelText("Status"), "out");
  expect(screen.getByText("Nothing matches.")).toBeInTheDocument();
});

test("Needs > QR code narrows the table and stays in the URL (FR-INV-51)", async () => {
  const f = await fixture();
  await act.bindCode(store, "ABCDEFGH23", f.tent);
  navigate("/items");
  mount();
  const user = userEvent.setup();
  const table = () => within(screen.getByRole("table"));
  expect(table().getByRole("link", { name: "Tent 1" })).toBeInTheDocument();
  await user.selectOptions(screen.getByLabelText("Needs"), "code");
  expect(table().queryByRole("link", { name: "Tent 1" })).not.toBeInTheDocument();
  expect(table().getByRole("link", { name: "Stove" })).toBeInTheDocument();
  expect(location.search).toContain("needs=code");
});

test("a search opens the generics it shows, and folds by hand come back with the search and the screen", async () => {
  const f = await fixture();
  await act.createGeneric(store, { name: "Pegs", home_location_id: f.cold });
  await act.markMissing(store, f.first);
  navigate("/items");
  mount();
  const user = userEvent.setup();
  // Shut, but still flagged.
  const tarpRow = within(screen.getByRole("table"))
    .getAllByRole("row")
    .find((r) => within(r).queryByRole("link", { name: "3x3 tarp" }))!;
  expect(within(tarpRow).getByText("Missing")).toBeInTheDocument();
  // Nothing to open, so nothing to click.
  expect(screen.getByText("0 in · 0 out")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Units of Pegs" })).not.toBeInTheDocument();

  const fold = () => screen.getByRole("button", { name: "Units of 3x3 tarp" });
  await user.click(fold());
  expect(fold()).toHaveAttribute("aria-expanded", "true");

  await user.type(screen.getByLabelText("Search"), "3x");
  await user.click(fold());
  await user.type(screen.getByLabelText("Search"), "3");
  expect(fold()).toHaveAttribute("aria-expanded", "false");
  await user.clear(screen.getByLabelText("Search"));
  expect(fold()).toHaveAttribute("aria-expanded", "true");

  await user.click(screen.getByRole("link", { name: "3x3 tarp #1" }));
  expect(location.pathname).toBe(`/items/${f.first}`);
  back("/");
  expect(await screen.findByRole("button", { name: "Units of 3x3 tarp" })).toHaveAttribute("aria-expanded", "true");
});

test("no camera, no Scan button", async () => {
  await fixture();
  navigate("/items");
  mount();
  expect(screen.getByRole("link", { name: "New item" })).toBeInTheDocument();
  expect(screen.queryByRole("link", { name: "Scan" })).not.toBeInTheDocument();
});

test("an item page puts its facts beside its history", async () => {
  const f = await fixture();
  navigate(`/items/${f.tent}`);
  mount();
  expect(screen.getByRole("heading", { level: 2 })).toHaveTextContent("Tent 1");
  const columns = document.querySelectorAll(".two-col > div");
  expect(columns).toHaveLength(2);
  expect(columns[0]!).toHaveTextContent("Cold locker / shelf 4");
  expect(columns[1]!).toHaveTextContent("History");
});

test("the phone list shows a generic's counts, and missing only when there are some", async () => {
  const f = await fixture();
  await checkOut(store, f.first, { event: "Fall Camp" });
  const cups = await act.createGeneric(store, { name: "Cups", home_location_id: f.cold });
  await act.addUnit(store, cups);
  const lost = await act.addUnit(store, f.tarp);
  await act.markMissing(store, lost);
  setWidth(PHONE);
  mount();
  reactAct(() => navigate("/items"));
  expect(screen.getByRole("link", { name: /3x3 tarp/ })).toHaveTextContent("1 in · 1 out · 1 missing");
  expect(screen.getByRole("link", { name: /Cups/ })).toHaveTextContent(/^Cups1 in · 0 out$/);
});

test("the phone list shows a pool's missing count only when it has some", async () => {
  const f = await fixture();
  const bowls = await act.createPool(store, { name: "Bowls", home_location_id: f.cold }, 10);
  await mv.checkOutPool(store, bowls, { count: 3 });
  setWidth(PHONE);
  mount();
  reactAct(() => navigate("/items"));
  expect(screen.getByRole("link", { name: /Bowls/ })).toHaveTextContent(/^Bowls7 in · 3 out$/);
  await reactAct(async () => {
    await mv.markPoolMissing(store, bowls, { count: 2 });
  });
  expect(screen.getByRole("link", { name: /Bowls/ })).toHaveTextContent("7 in · 1 out · 2 missing");
});

test("sorting by Status compares the counts as numbers", async () => {
  const f = await fixture();
  const crates = await act.createGeneric(store, { name: "Crates", home_location_id: f.cold });
  for (let i = 0; i < 10; i++) await act.addUnit(store, crates);
  navigate("/items");
  mount();
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: /^Status/ }));
  const rowText = () =>
    within(screen.getByRole("table"))
      .getAllByRole("row")
      .map((r) => r.textContent ?? "");
  const at = (s: string) => rowText().findIndex((t) => t.includes(s));
  expect(at("2 in · 0 out")).toBeGreaterThan(0);
  expect(at("2 in · 0 out")).toBeLessThan(at("10 in · 0 out"));
});

test("a phone keeps the list at /items, and has no sidebar", async () => {
  await fixture();
  setWidth(PHONE);
  mount();
  // Home holds the sections behind the menu, not a sidebar, and shows no list until asked.
  expect(screen.queryByRole("navigation", { name: "Sections" })).not.toBeInTheDocument();
  expect(screen.queryByRole("link", { name: /Tent 1/ })).not.toBeInTheDocument();
  expect(screen.queryByRole("table")).not.toBeInTheDocument();

  reactAct(() => navigate("/items"));
  expect(screen.getByRole("link", { name: /Tent 1/ })).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Scan" })).toBeInTheDocument();
  expect(screen.queryByRole("table")).not.toBeInTheDocument();
});

test("the table's search, filter and sort live in the URL, and back brings them back", async () => {
  const f = await fixture();
  navigate("/items");
  mount();
  const user = userEvent.setup();

  await user.type(screen.getByLabelText("Search"), "t");
  const table = within(screen.getByRole("table"));
  await user.click(table.getByRole("button", { name: /^Home/ }));
  await user.click(table.getByRole("button", { name: /^Home/ }));
  await user.selectOptions(screen.getByLabelText("Location"), f.cold);
  expect(location.pathname + location.search).toBe(`/items?q=t&location=${f.cold}&sort=home&dir=down`);

  await user.click(screen.getByRole("link", { name: "Tent 1" }));
  expect(location.pathname).toBe(`/items/${f.tent}`);

  // One step back, however many keystrokes went into the search.
  await user.click(screen.getByRole("button", { name: "Back" }));
  expect(location.pathname + location.search).toBe(`/items?q=t&location=${f.cold}&sort=home&dir=down`);
  expect(screen.getByLabelText("Search")).toHaveValue("t");
  expect(screen.getByLabelText("Location")).toHaveValue(f.cold);
  expect(screen.getByRole("columnheader", { name: /Home/ })).toHaveAttribute("aria-sort", "descending");
});

test("the desk home ignores list parameters meant for the table", async () => {
  await fixture();
  navigate("/?q=nothing-matches-this");
  mount();
  expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("Gear Tracker");
  expect(screen.getByText("Nothing is out.")).toBeInTheDocument();
});

async function categorised() {
  const f = await fixture();
  const camp = await act.createCategory(store, "Camp kitchen");
  const shelter = await act.createCategory(store, "Shelter");
  await act.updateItem(store, f.stove, { category_ids: [camp] });
  await act.updateItem(store, f.tent, { category_ids: [camp, shelter] });
  return { ...f, camp, shelter };
}

const headings = () =>
  within(screen.getByRole("table"))
    .getAllByRole("rowheader")
    .map((h) => h.textContent);
const body = () =>
  within(screen.getByRole("table"))
    .getAllByRole("row")
    .slice(1)
    .map(
      (r) =>
        within(r).queryAllByRole("link")[0]?.textContent ??
        `[${within(r).getByRole("rowheader").textContent?.replace(/^[▾▸]/, "")}]`,
    );

test("the inventory columns run Name, Home, Status, Category, Flags", async () => {
  await categorised();
  navigate("/items");
  mount();
  expect(
    within(screen.getByRole("table"))
      .getAllByRole("columnheader")
      .map((h) => h.textContent?.trim()),
  ).toEqual(["Name ▲", "Home", "Status", "Category", "Flags"]);
});

test("no categories, no group checkbox", async () => {
  await fixture();
  navigate("/items");
  mount();
  expect(screen.queryByRole("checkbox", { name: "Group by category" })).not.toBeInTheDocument();
});

test("grouping by category puts rows under folding headings (FR-INV-74)", async () => {
  await categorised();
  navigate("/items");
  mount();
  const user = userEvent.setup();

  await user.click(screen.getByRole("checkbox", { name: "Group by category" }));
  expect(location.search).toContain("group=category");
  expect(screen.queryByRole("columnheader", { name: /^Category/ })).not.toBeInTheDocument();
  expect(body()).toEqual(["[Camp kitchen]", "Stove", "Tent 1", "[Shelter]", "Tent 1", "[No category]", "3x3 tarp"]);
  expect(headings()).toHaveLength(3);

  const fold = screen.getByRole("button", { name: "Category Camp kitchen" });
  expect(fold).toHaveAttribute("aria-expanded", "true");
  await user.click(fold);
  expect(fold).toHaveAttribute("aria-expanded", "false");
  expect(body()).toEqual(["[Camp kitchen]", "[Shelter]", "Tent 1", "[No category]", "3x3 tarp"]);
  await user.click(fold);
  expect(body()).toContain("Stove");

  // Sorting by Category has no column while grouped, so it falls back to name.
  navigate("/items?group=category&sort=category");
  expect(body().slice(0, 3)).toEqual(["[Camp kitchen]", "Stove", "Tent 1"]);

  await user.click(screen.getByRole("checkbox", { name: "Group by category" }));
  expect(location.search).not.toContain("group");
  expect(screen.getByRole("columnheader", { name: /^Category/ })).toBeInTheDocument();
});

test("a category shut during a search stays shut while it is refined, and is open for another search", async () => {
  await categorised();
  navigate("/items?group=category");
  mount();
  const user = userEvent.setup();
  const fold = () => screen.getByRole("button", { name: "Category Camp kitchen" });
  const search = () => screen.getByLabelText("Search");

  await user.type(search(), "tent");
  await user.click(fold());
  expect(fold()).toHaveAttribute("aria-expanded", "false");
  await user.type(search(), "{Backspace}");
  expect(fold()).toHaveAttribute("aria-expanded", "false");
  await user.type(search(), "t");
  expect(fold()).toHaveAttribute("aria-expanded", "false");

  reactAct(() => navigate("/items?group=category&q=stove", true));
  expect(fold()).toHaveAttribute("aria-expanded", "true");
  reactAct(() => navigate("/items?group=category&q=tent", true));
  expect(fold()).toHaveAttribute("aria-expanded", "true");

  await user.click(fold());
  expect(fold()).toHaveAttribute("aria-expanded", "false");
  await user.clear(search());
  expect(fold()).toHaveAttribute("aria-expanded", "true");
  await user.type(search(), "tent");
  expect(fold()).toHaveAttribute("aria-expanded", "true");
});

test("a category shut during a search is open for another that starts with the same letter", async () => {
  await categorised();
  navigate("/items?group=category");
  mount();
  const user = userEvent.setup();
  const fold = () => screen.getByRole("button", { name: "Category Camp kitchen" });
  const search = () => screen.getByLabelText("Search");

  await user.type(search(), "tent");
  await user.click(fold());
  await user.type(search(), "{Backspace}{Backspace}{Backspace}");
  expect(fold()).toHaveAttribute("aria-expanded", "false");
  await user.type(search(), "o");
  expect(fold()).toHaveAttribute("aria-expanded", "true");
});

test("a fold set in a search is not carried along when another fold is toggled", async () => {
  await categorised();
  navigate("/items?group=category");
  mount();
  const user = userEvent.setup();
  const fold = (n: string) => screen.getByRole("button", { name: `Category ${n}` });
  const search = () => screen.getByLabelText("Search");

  await user.type(search(), "tent");
  await user.click(fold("Camp kitchen"));
  await user.type(search(), "{Backspace}{Backspace}{Backspace}");
  await user.click(fold("Shelter"));
  await user.type(search(), "o");
  expect(fold("Camp kitchen")).toHaveAttribute("aria-expanded", "true");
});

test("a fold toggled in one search keeps the folds set earlier in the run for their own search", async () => {
  await categorised();
  navigate("/items?group=category");
  mount();
  const user = userEvent.setup();
  const fold = (n: string) => screen.getByRole("button", { name: `Category ${n}` });
  const search = () => screen.getByLabelText("Search");

  await user.type(search(), "to");
  await user.click(fold("Camp kitchen"));
  await user.type(search(), "{Backspace}e");
  await user.click(fold("Shelter"));
  expect(fold("Camp kitchen")).toHaveAttribute("aria-expanded", "true");
  await user.type(search(), "{Backspace}o");
  expect(fold("Camp kitchen")).toHaveAttribute("aria-expanded", "false");
});

test("refining a search adds no history write for the folds", async () => {
  await categorised();
  navigate("/items");
  mount();
  const user = userEvent.setup();
  const spy = vi.spyOn(history, "replaceState");
  await user.type(screen.getByLabelText("Search"), "tent");
  const runs = new Set(spy.mock.calls.map((c) => (c[0] as { screen?: { foldRun?: unknown } })?.screen?.foldRun));
  runs.delete(undefined);
  spy.mockRestore();
  expect(runs.size).toBe(1);
});

test("Option-click on a fold sets every fold of its kind (FR-INV-75)", async () => {
  await categorised();
  navigate("/items?group=category");
  mount();
  const user = userEvent.setup();
  const expanded = (name: string) => screen.getByRole("button", { name }).getAttribute("aria-expanded");

  await user.keyboard("{Alt>}");
  await user.click(screen.getByRole("button", { name: "Category Shelter" }));
  await user.keyboard("{/Alt}");
  expect(["Camp kitchen", "Shelter", "No category"].map((n) => expanded(`Category ${n}`))).toEqual([
    "false",
    "false",
    "false",
  ]);

  await user.keyboard("{Alt>}");
  await user.click(screen.getByRole("button", { name: "Category Shelter" }));
  await user.keyboard("{/Alt}");
  expect(expanded("Category Camp kitchen")).toBe("true");

  await user.keyboard("{Alt>}");
  await user.click(screen.getByRole("button", { name: "Units of 3x3 tarp" }));
  await user.keyboard("{/Alt}");
  expect(expanded("Units of 3x3 tarp")).toBe("true");
  expect(body()).toContain("3x3 tarp #1");
});

test("category folds shut while browsing start open again for a search", async () => {
  await categorised();
  navigate("/items?group=category");
  mount();
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Category Camp kitchen" }));
  expect(screen.getByRole("button", { name: "Category Camp kitchen" })).toHaveAttribute("aria-expanded", "false");
  await user.type(screen.getByLabelText("Search"), "t");
  expect(screen.getByRole("button", { name: "Category Camp kitchen" })).toHaveAttribute("aria-expanded", "true");
});

test("the row count is the same grouped or not, and folds do not change it", async () => {
  await categorised();
  navigate("/items");
  mount();
  const user = userEvent.setup();
  expect(screen.getByText("3 rows")).toBeInTheDocument();
  await user.click(screen.getByRole("checkbox", { name: "Group by category" }));
  expect(screen.getByText("3 rows")).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Category Camp kitchen" }));
  expect(screen.getByText("3 rows")).toBeInTheDocument();
});

test("grouped with a sort on Category, Name shows ascending and its first click turns it around", async () => {
  await categorised();
  navigate("/items?group=category&sort=category&dir=down");
  mount();
  const name = () => screen.getByRole("columnheader", { name: /^Name/ });
  expect(name()).toHaveAttribute("aria-sort", "ascending");
  expect(name()).toHaveTextContent("▲");
  await userEvent.setup().click(screen.getByRole("button", { name: /^Name/ }));
  expect(location.search).toContain("dir=down");
  expect(location.search).not.toContain("sort=");
  expect(name()).toHaveAttribute("aria-sort", "descending");
});

test("a sort on Category survives grouping and ungrouping", async () => {
  await categorised();
  navigate("/items?sort=category");
  mount();
  const user = userEvent.setup();
  await user.click(screen.getByRole("checkbox", { name: "Group by category" }));
  expect(location.search).toContain("sort=category");
  await user.click(screen.getByRole("checkbox", { name: "Group by category" }));
  expect(location.search).toContain("sort=category");
  expect(screen.getByRole("columnheader", { name: /^Category/ })).toHaveAttribute("aria-sort", "ascending");
});
