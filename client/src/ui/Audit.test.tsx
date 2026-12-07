import { act as reactAct, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, test, vi } from "vitest";
import * as act from "../lib/actions";
import { createApi, type ServerEvent } from "../lib/api";
import type { Store } from "../lib/store";
import { Audit } from "./Audit";
import { openStore } from "./codeTestKit";
import { alice, carol, seedUsers } from "./moveTestKit";

// The whole log on one screen, for an Admin, filtered (FR-USR-24).
const T0 = 1_756_684_800_000; // 2025-09-01 00:00 UTC, which is 2025-08-31 17:00 in Vancouver.

let store: Store;
let tent: string;
let asked: URLSearchParams[];
/** What the server holds, newest first, as /audit answers. */
let log: ServerEvent[];
/** Who the first page says has an entry. */
let actors: string[] | undefined;

let n = 0;
const serverEvent = (over: Partial<ServerEvent>): ServerEvent => ({
  id: `0400000000000000000000${String(++n).padStart(4, "0")}`,
  entity_type: "item",
  entity_id: tent,
  type: "checked_out",
  actor_id: "alice",
  device_id: "phone-a",
  device_seq: n,
  occurred_at: T0,
  clock_offset: 0,
  effective_at: T0,
  received_at: T0,
  seq: n,
  payload: {},
  ...over,
});

const fetchFake = async (input: string | URL | Request): Promise<Response> => {
  const url = new URL(String(input), "http://x");
  asked.push(url.searchParams);
  const first = url.searchParams.get("offset") === null;
  const body = { events: log, more: log.length > 1 && first, ...(first && actors && { actors }), server_time: T0 };
  return new Response(JSON.stringify(body), { status: 200 });
};

const api = () => createApi({ fetch: fetchFake, token: () => "t" });
const mount = () => render(<Audit store={store} api={api()} />);
const user = userEvent.setup();

beforeEach(async () => {
  n = 0;
  asked = [];
  store = await openStore();
  await seedUsers(store, [alice, carol]);
  tent = await act.createItem(store, { name: "Tent 1" });
  log = [];
  actors = ["alice", "carol"];
});

test("every kind of event on one screen, said in words, newest first", async () => {
  log = [
    serverEvent({
      entity_type: "user",
      entity_id: "carol",
      type: "field_changed",
      payload: { field: "role", value: "admin", old: "user" },
    }),
    serverEvent({ type: "field_changed", payload: { field: "name", value: "Tent 1", old: "Tent" } }),
    serverEvent({ type: "checked_out", actor_id: "carol" }),
    serverEvent({ type: "cleaning_started", actor_id: "carol", payload: { cleaner: "Sam", count: 3 } }),
    serverEvent({ type: "cleaning_ended", actor_id: "carol", payload: { cleaner: "Sam" } }),
    serverEvent({ type: "cleaner_corrected", actor_id: "carol", payload: { cleaner: "Pat" } }),
  ];
  mount();

  const list = await screen.findByRole("list", { name: "Audit log" });
  expect(
    within(list)
      .getAllByRole("listitem")
      .map((li) => li.querySelector("summary")?.textContent),
  ).toEqual([
    "Role: user → admin · Carol · Alice · 2025-08-31 17:00",
    "Name: Tent → Tent 1 · Tent 1 · Alice · 2025-08-31 17:00",
    "Checked out · Tent 1 · Carol · 2025-08-31 17:00",
    "Sent home with Sam · 3 · Tent 1 · Carol · 2025-08-31 17:00",
    "Back from Sam · Tent 1 · Carol · 2025-08-31 17:00",
    "Cleaner corrected to Pat · Tent 1 · Carol · 2025-08-31 17:00",
  ]);
});

test("tapping a row shows every detail of the event", async () => {
  log = [
    serverEvent({
      type: "checked_out",
      actor_id: "carol",
      device_id: "phone-b",
      received_at: T0 + 3_600_000,
      payload: { holder_id: "carol", count: 2, event: "Camp", note: null },
    }),
  ];
  mount();

  const list = await screen.findByRole("list", { name: "Audit log" });
  await user.click(within(list).getByText(/^Checked out · 2/));
  const lines = within(list)
    .getAllByRole("term")
    .map((dt) => [dt.textContent, dt.nextElementSibling?.textContent]);
  expect(lines).toEqual([
    ["Item", "Tent 1"],
    ["Holder", "Carol"],
    ["Count", "2"],
    ["Event", "Camp"],
    ["When", "2025-08-31 17:00"],
    ["Recorded", "2025-08-31 18:00"],
    ["Device", "phone-b"],
  ]);
});

test("an expanded row links to its item", async () => {
  log = [serverEvent({ type: "checked_out", payload: { count: 1 } })];
  mount();

  const list = await screen.findByRole("list", { name: "Audit log" });
  await user.click(within(list).getByText(/^Checked out/));
  const lines = within(list)
    .getAllByRole("term")
    .map((dt) => dt.textContent);
  expect(lines[0]).toBe("Item");
  await user.click(within(list).getByRole("link", { name: "Tent 1" }));
  expect(location.pathname).toBe(`/items/${tent}`);
});

test("a code's rows name the item it was on then, never the code (FR-TAG-17)", async () => {
  const tent2 = await act.createItem(store, { name: "Tent 2" });
  const code = { entity_type: "code", entity_id: "AAAAAAAAAA" };
  log = [
    serverEvent({ ...code, type: "code_bound", payload: { item_id: tent2 } }),
    serverEvent({ ...code, type: "code_released" }),
    serverEvent({ ...code, type: "code_bound", payload: { item_id: tent } }),
    serverEvent({ ...code, type: "created" }),
  ];
  mount();

  const list = await screen.findByRole("list", { name: "Audit log" });
  expect(
    within(list)
      .getAllByRole("listitem")
      .map((li) => li.querySelector("summary")?.textContent),
  ).toEqual([
    "Code assigned · Tent 2 · Alice · 2025-08-31 17:00",
    "Code freed · Tent 1 · Alice · 2025-08-31 17:00",
    "Code assigned · Tent 1 · Alice · 2025-08-31 17:00",
    "Created · QR code · Alice · 2025-08-31 17:00",
  ]);
});

test("narrowing by event, person, and a range of days asks the server, not the device", async () => {
  log = [serverEvent({})];
  mount();
  await screen.findByRole("list", { name: "Audit log" });

  await user.selectOptions(screen.getByLabelText("What happened"), "Checked out");
  await user.selectOptions(screen.getByLabelText("Person"), "Carol");
  await user.type(screen.getByLabelText("From"), "2025-08-01");
  await user.type(screen.getByLabelText("To"), "2025-08-31");

  const last = asked.at(-1)!;
  expect(Object.fromEntries(last)).toEqual({
    type: "checked_out",
    actor: "carol",
    from: "2025-08-01",
    to: "2025-08-31",
  });
});

test("the person filter offers only people with an entry in the log (FR-USR-36)", async () => {
  actors = ["carol"];
  mount();
  const person = screen.getByLabelText("Person");
  await within(person).findByRole("option", { name: "Carol" });
  await vi.waitFor(() =>
    expect(
      within(person)
        .getAllByRole("option")
        .map((o) => o.textContent),
    ).toEqual(["Anyone", "Carol"]),
  );
});

test("a server that sends no actors leaves everyone known in the person filter", async () => {
  actors = undefined;
  log = [serverEvent({})];
  mount();
  await screen.findByRole("list", { name: "Audit log" });
  const person = screen.getByLabelText("Person");
  expect(
    within(person)
      .getAllByRole("option")
      .map((o) => o.textContent),
  ).toEqual(["Anyone", "Alice", "Carol"]);
});

test("a long log comes a page at a time", async () => {
  log = [serverEvent({}), serverEvent({ type: "checked_in" })];
  mount();

  const list = await screen.findByRole("list", { name: "Audit log" });
  expect(within(list).getAllByRole("listitem")).toHaveLength(2);

  // The next page holds the two older rows.
  log = [serverEvent({}), serverEvent({})];
  await user.click(screen.getByRole("button", { name: "Show more" }));
  expect(within(await screen.findByRole("list", { name: "Audit log" })).getAllByRole("listitem")).toHaveLength(4);
  expect(asked.at(-1)!.get("offset")).toBe("2");
  // That page said there was no more; the button goes.
  expect(screen.queryByRole("button", { name: "Show more" })).not.toBeInTheDocument();
});

test("a row that the next page repeats, because something newer landed in between, is drawn once", async () => {
  const [first, second] = [serverEvent({}), serverEvent({ type: "checked_in" })];
  log = [first, second];
  mount();
  await screen.findByRole("list", { name: "Audit log" });

  // Before the second page is asked for, a new event pushes `second` down to the next page.
  log = [second, serverEvent({ type: "recounted" })];
  await user.click(screen.getByRole("button", { name: "Show more" }));

  const list = await screen.findByRole("list", { name: "Audit log" });
  expect(within(list).getAllByRole("listitem")).toHaveLength(3);
  expect(asked.at(-1)!.get("offset")).toBe("2");
});

test("with no signal it says so, because the whole log is on the server", async () => {
  const offline = createApi({
    fetch: vi.fn(async () => {
      throw new TypeError("failed to fetch");
    }),
    token: () => "t",
  });
  render(<Audit store={store} api={offline} />);
  expect(await screen.findByRole("alert")).toHaveTextContent("Needs a connection");
});

/** Fails until `state.up`, then answers like the server. Fails as a dead network unless given a status. */
function flaky(up: boolean, status?: number) {
  const state = { up };
  const api = createApi({
    fetch: async (input) => {
      if (!state.up) {
        if (status === undefined) throw new TypeError("failed to fetch");
        return new Response(JSON.stringify({ error: "down", message: "Server trouble" }), { status });
      }
      return fetchFake(input);
    },
    token: () => "t",
  });
  return { state, api };
}

const rowCount = () => within(screen.getByRole("list", { name: "Audit log" })).getAllByRole("listitem").length;

test("back online, the log loads again with the same filters", async () => {
  log = [serverEvent({})];
  const { state, api } = flaky(false);
  render(<Audit store={store} api={api} />);
  await screen.findByText(/Needs a connection/);
  await user.selectOptions(screen.getByLabelText("What happened"), "checked_out");
  await screen.findByText(/Needs a connection/);

  state.up = true;
  await reactAct(async () => window.dispatchEvent(new Event("online")));

  expect(await screen.findByRole("list", { name: "Audit log" })).toBeInTheDocument();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(asked.at(-1)!.get("type")).toBe("checked_out");
});

test("a successful sync loads the log again, for when only the server was down", async () => {
  log = [serverEvent({})];
  const { state, api } = flaky(false, 502);
  render(<Audit store={store} api={api} />);
  await screen.findByText("Server trouble");

  state.up = true;
  await reactAct(() => store.setMeta({ last_sync_at: T0 }));

  expect(await screen.findByRole("list", { name: "Audit log" })).toBeInTheDocument();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

test("a refusal is not asked again after a sync", async () => {
  log = [serverEvent({})];
  const { state, api } = flaky(false, 403);
  render(<Audit store={store} api={api} />);
  await screen.findByText("Server trouble");
  const calls = asked.length;

  state.up = true;
  await reactAct(() => store.setMeta({ last_sync_at: T0 }));
  await reactAct(async () => window.dispatchEvent(new Event("online")));

  expect(asked).toHaveLength(calls);
  expect(screen.getByRole("alert")).toHaveTextContent("Server trouble");
});

test("an error it does not know is shown plainly and not asked again after a sync", async () => {
  const hush = vi.spyOn(console, "error").mockImplementation(() => {});
  const calls = vi.fn();
  // A body of `null` makes the client itself throw, which is neither Offline nor an ApiError.
  const api = createApi({
    fetch: async () => {
      calls();
      return new Response("null", { status: 200 });
    },
    token: () => "t",
  });
  render(<Audit store={store} api={api} />);
  expect(await screen.findByRole("alert")).toHaveTextContent("Something went wrong.");
  expect(hush).toHaveBeenCalled();

  await reactAct(() => store.setMeta({ last_sync_at: T0 }));
  await reactAct(async () => window.dispatchEvent(new Event("online")));

  expect(calls).toHaveBeenCalledTimes(1);
  hush.mockRestore();
});

test("a new filter whose first page fails does not sit above the last filter's rows", async () => {
  log = [serverEvent({}), serverEvent({ type: "checked_in" })];
  const { state, api } = flaky(true);
  render(<Audit store={store} api={api} />);
  await screen.findByRole("list", { name: "Audit log" });

  state.up = false;
  await user.selectOptions(screen.getByLabelText("What happened"), "checked_out");
  await screen.findByText(/Needs a connection/);

  expect(screen.queryByRole("list", { name: "Audit log" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Show more" })).not.toBeInTheDocument();
});

test("a failed Show more asks for the same page again and keeps the rows shown", async () => {
  log = [serverEvent({}), serverEvent({ type: "checked_in" })];
  const { state, api } = flaky(true);
  render(<Audit store={store} api={api} />);
  await screen.findByRole("list", { name: "Audit log" });

  state.up = false;
  await user.click(screen.getByRole("button", { name: "Show more" }));
  await screen.findByText(/Needs a connection/);
  expect(rowCount()).toBe(2);

  state.up = true;
  log = [serverEvent({}), serverEvent({})];
  await reactAct(async () => window.dispatchEvent(new Event("online")));

  await waitFor(() => expect(rowCount()).toBe(4));
  expect(asked.at(-1)!.get("offset")).toBe("2");
});

test("opened from an item, it asks for that item, and can let go of it (FR-USR-37)", async () => {
  render(<Audit store={store} api={api()} item={tent} />);
  expect(await screen.findByText("Item: Tent 1")).toBeInTheDocument();
  expect(asked.at(-1)?.get("item")).toBe(tent);

  await user.click(screen.getByRole("link", { name: "Show every item" }));
  expect(location.pathname + location.search).toBe("/settings/audit");
});

test("a User cannot read it", async () => {
  await store.setMeta({ user: { id: "carol", name: "Carol", role: "user", active: true } });
  mount();
  expect(await screen.findByText("Admins only.")).toBeInTheDocument();
  expect(asked).toEqual([]);
});
