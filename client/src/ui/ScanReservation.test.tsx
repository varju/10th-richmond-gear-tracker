import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test } from "vitest";
import * as act from "../lib/actions";
import { item } from "../lib/inventory";
import { checkOutUnplanned } from "../lib/unplannedTestKit";
import * as mv from "../lib/movement";
import * as res from "../lib/reservations";
import { navigate } from "../lib/router";
import type { Store } from "../lib/store";
import { unsaved } from "../lib/unsaved";
import { openStore, printCodes } from "./codeTestKit";
import { type FakeCamera, fakeCamera, stopFakeCamera } from "./scanTestKit";
import { alice, carol, renderInShell, seedUsers } from "./moveTestKit";
import { Scan } from "./Scan";

// Packing for a camp: the session seeded with the reservation (S-RES-02, S-RES-03, S-RES-04).
let store: Store;
let tent: string;
let tent2: string;
let tarp: string;
let stove: string;
let fall: string;

/** How far the store's clock has been moved on. */
let ahead = 0;

let camera: FakeCamera;

beforeEach(async () => {
  camera = fakeCamera();
  ahead = 0;
  store = await openStore(() => ahead);
  await seedUsers(store, [alice, carol]);
  await printCodes(store, ["AAAAAAAAAA", "BBBBBBBBBB"]);
  const cold = await act.createLocation(store, "Cold locker");
  const warm = await act.createLocation(store, "Warm locker");
  const tents = await act.createGeneric(store, { name: "4-person tent", home_location_id: cold });
  tent = await act.addUnit(store, tents);
  tent2 = await act.addUnit(store, tents);
  tarp = await act.createItem(store, { name: "Tarp", home_location_id: warm });
  stove = await act.createItem(store, { name: "Stove", home_location_id: warm });
  await act.bindCode(store, "AAAAAAAAAA", tent);
  await act.bindCode(store, "BBBBBBBBBB", stove);
  fall = await res.createReservation(store, {
    event: "Fall Camp",
    starts: "2026-10-02",
    ends: "2026-10-04",
    items: [tarp, tent],
    generics: [{ item_id: tents, quantity: 1 }],
  });
  // The way in: the reservation's page, then its packing session.
  navigate(`/events/${fall}`);
  navigate(`/scan?reservation=${fall}`);
});

afterEach(() => {
  unsaved.cancel();
  stopFakeCamera();
});

const user = userEvent.setup();
const remaining = () => screen.getByRole("region", { name: "Remaining" });
const rows = () => within(remaining()).queryAllByRole("button");

test("packing takes the event from the reservation, not the device's session, and lists what is left, by home (FR-RES-02, FR-RES-03)", async () => {
  await store.setMeta({ session_event: "Something else", session_event_at: store.now() });
  renderInShell(<Scan store={store} native />);
  expect(await screen.findByText("Event: Fall Camp")).toBeInTheDocument();
  // Nobody changes a reservation's event from the packing screen.
  expect(screen.queryByRole("button", { name: "Change" })).not.toBeInTheDocument();
  expect(store.meta.session_event).toBe("Something else");
  expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("Pack");

  expect(rows().map((b) => b.textContent)).toEqual(["4-person tent #1Cold locker", "TarpWarm locker"]);
  expect(remaining()).toHaveTextContent("0 of 1 × 4-person tent");
});

test("packing never runs out like a plain session: hours on, a card check-out still stamps the reservation (FR-RES-24)", async () => {
  renderInShell(<Scan store={store} native />);
  await screen.findByText("Event: Fall Camp");
  ahead += 5 * 3_600_000;
  await camera.scan("AAAAAAAAAA");
  await user.click(
    within(await screen.findByRole("region", { name: "4-person tent #1" })).getByRole("button", { name: "Check out" }),
  );
  expect(screen.queryByRole("region", { name: "Which event" })).not.toBeInTheDocument();
  await screen.findByText(/^Checked out · 4-person tent #1/);
  expect(item(store.state, tent)?.movement).toMatchObject({ event: "Fall Camp", reservation_id: fall });

  // The same as a row of the list.
  await user.click(within(remaining()).getByRole("button", { name: /^Tarp/ }));
  await waitFor(() =>
    expect(item(store.state, tarp)?.movement).toMatchObject({ event: "Fall Camp", reservation_id: fall }),
  );
});

test("a scan ticks an item off; an unlisted one is appended with no fuss (FR-RES-07)", async () => {
  renderInShell(<Scan store={store} native />);
  await camera.scan("AAAAAAAAAA");
  await user.click(screen.getByRole("button", { name: "Check out" }));
  await screen.findByText(/^Checked out · 4-person tent #1/);
  expect(rows().map((b) => b.textContent)).toEqual(["TarpWarm locker"]);
  expect(item(store.state, tent)?.movement?.event).toBe("Fall Camp");

  await camera.scan("BBBBBBBBBB");
  await user.click(screen.getByRole("button", { name: "Check out" }));
  await screen.findByText(/^Checked out · Stove/);
  expect(item(store.state, stove)).toMatchObject({ status: "out", holder_id: "alice" });
  expect(rows().map((b) => b.textContent)).toEqual(["TarpWarm locker"]);

  // The stove was not on the list. It joins it, and shows as ticked (S-RES-04), hidden until asked for.
  await waitFor(() => expect(res.reservation(store.state, fall)?.items).toEqual([tarp, tent, stove]));
  expect(store.pending.at(-1)).toMatchObject({ type: "item_added", entity_id: fall, payload: { item_id: stove } });
  expect(remaining()).not.toHaveTextContent("✓ Stove");
  await user.click(within(remaining()).getByRole("checkbox", { name: "Show packed" }));
  expect(remaining()).toHaveTextContent("✓ Stove");
});

test("a line never returned from the last trip names who has it; its tap offers a transfer that packs it (FR-RES-22)", async () => {
  await store.setMeta({ user: carol });
  await mv.checkOut(store, tarp, { event: "Spring Camp" });
  await store.setMeta({ user: alice });
  renderInShell(<Scan store={store} native />);
  await screen.findByText("Event: Fall Camp");
  expect(rows().map((b) => b.textContent)).toEqual(["4-person tent #1Cold locker", "TarpOut · Carol"]);

  // Not a check-out that fails: the card, with the transfer on it (FR-OUT-12).
  await user.click(within(remaining()).getByRole("button", { name: /^Tarp/ }));
  const card = await screen.findByRole("region", { name: "Tarp" });
  expect(card).toHaveTextContent("Out with Carol");
  await user.click(within(card).getByRole("button", { name: "Take over" }));
  await screen.findByText("Transferred · Tarp");
  expect(item(store.state, tarp)).toMatchObject({ status: "out", holder_id: "alice" });
  expect(item(store.state, tarp)?.movement).toMatchObject({ event: "Fall Camp", reservation_id: fall });
  expect(rows().map((b) => b.textContent)).toEqual(["4-person tent #1Cold locker"]);
});

test("handing gear to someone else while packing does not pack it (FR-OUT-26, FR-RES-23)", async () => {
  await seedUsers(store, [alice, carol]);
  await checkOutUnplanned(store, stove, "Spring Camp");
  renderInShell(<Scan store={store} native />);
  await screen.findByText("Event: Fall Camp");
  await camera.scan("BBBBBBBBBB");
  const card = await screen.findByRole("region", { name: "Stove" });
  await user.click(within(card).getByRole("button", { name: "Transfer to…" }));
  await user.click(within(screen.getByRole("region", { name: "Transfer to" })).getByRole("button", { name: "Carol" }));
  await screen.findByText("Transferred to Carol · Stove");
  expect(item(store.state, stove)).toMatchObject({ holder_id: "carol" });
  expect(item(store.state, stove)?.movement).toMatchObject({ reservation_id: null });
  expect(res.reservation(store.state, fall)?.items).toEqual([tarp, tent]);
  expect(store.pending.some((e) => e.type === "item_added")).toBe(false);
});

test("packed lines are hidden until Show packed is ticked (FR-RES-21)", async () => {
  renderInShell(<Scan store={store} native />);
  await mv.checkOut(store, tarp, { event: "Fall Camp", reservation_id: fall });
  await waitFor(() => expect(rows().map((b) => b.textContent)).toEqual(["4-person tent #1Cold locker"]));
  expect(within(remaining()).queryByRole("checkbox", { name: "Show packed" })).toBeInTheDocument();
  expect(remaining()).not.toHaveTextContent("✓ Tarp");

  await user.click(within(remaining()).getByRole("checkbox", { name: "Show packed" }));
  expect(remaining()).toHaveTextContent("✓ Tarp");

  await user.click(within(remaining()).getByRole("checkbox", { name: "Show packed" }));
  expect(remaining()).not.toHaveTextContent("✓ Tarp");
});

test("a unit that overflows a full generic line raises the line instead (FR-RES-07)", async () => {
  const tents = item(store.state, tent)!.parent_id!;
  const tent3 = await act.addUnit(store, tents);
  renderInShell(<Scan store={store} native />);

  // One tent fills the line that was asked for; the list does not grow.
  await mv.checkOut(store, tent2, { event: "Fall Camp", reservation_id: fall });
  await res.addExtra(store, fall, tent2);
  await user.click(await within(remaining()).findByRole("checkbox", { name: "Show packed" }));
  await waitFor(() => expect(remaining()).toHaveTextContent("✓ 1 × 4-person tent"));
  expect(res.reservation(store.state, fall)?.generics).toEqual([{ item_id: tents, quantity: 1 }]);

  await mv.checkOut(store, tent3, { event: "Fall Camp", reservation_id: fall });
  await res.addExtra(store, fall, tent3);
  await waitFor(() => expect(remaining()).toHaveTextContent("✓ 2 × 4-person tent"));
  expect(res.reservation(store.state, fall)?.items).toEqual([tarp, tent]);
});

test("gear with no sticker is ticked off from the list itself (FR-OUT-02)", async () => {
  renderInShell(<Scan store={store} native />);
  await user.click(within(remaining()).getByRole("button", { name: /Tarp/ }));
  expect((await screen.findByText(/^Checked out · Tarp/)).closest(".confirmed")).toHaveAttribute("role", "status");
  expect(item(store.state, tarp)).toMatchObject({
    status: "out",
    movement: expect.objectContaining({ event: "Fall Camp" }),
  });
  expect(rows().map((b) => b.textContent)).toEqual(["4-person tent #1Cold locker"]);
});

test("a line ticked off the list opens its item from the confirmation (FR-OUT-53)", async () => {
  renderInShell(<Scan store={store} native />);
  await user.click(within(remaining()).getByRole("button", { name: /Tarp/ }));
  await user.click(await screen.findByRole("link", { name: /^Checked out · Tarp/ }));
  expect(location.pathname).toBe(`/items/${tarp}`);
});

test("a unit ticked off the list opens the unit, not its generic (FR-OUT-53)", async () => {
  renderInShell(<Scan store={store} native />);
  await user.click(within(remaining()).getByRole("button", { name: /4-person tent #1/ }));
  await user.click(await screen.findByRole("link", { name: /^Checked out · 4-person tent #1/ }));
  expect(location.pathname).toBe(`/items/${tent}`);
});

test("checking an item off the list silences its bound code", async () => {
  renderInShell(<Scan store={store} native />);
  await user.click(within(remaining()).getByRole("button", { name: /4-person tent #1/ }));
  expect((await screen.findByText(/^Checked out · 4-person tent #1/)).closest(".confirmed")).toHaveAttribute(
    "role",
    "status",
  );
  await camera.scan("AAAAAAAAAA");
  expect(screen.queryByRole("region", { name: "4-person tent #1" })).not.toBeInTheDocument();
});

test("any unit of a reserved generic counts toward it; a full line waits under Show packed (FR-RES-21)", async () => {
  renderInShell(<Scan store={store} native />);
  expect(remaining()).toHaveTextContent("0 of 1 × 4-person tent");
  await mv.checkOut(store, tent2, { event: "Fall Camp", reservation_id: fall });
  await waitFor(() => expect(remaining()).not.toHaveTextContent("× 4-person tent"));
  const show = within(remaining()).getByRole("checkbox", { name: "Show packed" });
  expect(show).not.toBeChecked();
  await user.click(show);
  expect(remaining()).toHaveTextContent("✓ 1 × 4-person tent");
});

test("Finish with items unscanned names them; Finish anyway leaves (FR-RES-04)", async () => {
  renderInShell(<Scan store={store} native />);
  await user.click(screen.getByRole("button", { name: "Finish" }));
  const ask = screen.getByRole("group", { name: "Finish" });
  expect(within(ask).getByRole("alert")).toHaveTextContent("Not scanned: 4-person tent #1, Tarp, 1 × 4-person tent.");

  await user.click(within(ask).getByRole("button", { name: "Keep packing" }));
  expect(screen.queryByRole("group", { name: "Finish" })).not.toBeInTheDocument();
  expect(location.pathname).toBe("/scan");

  await user.click(screen.getByRole("button", { name: "Finish" }));
  await user.click(screen.getByRole("button", { name: "Finish anyway" }));
  expect(location.pathname).toBe(`/events/${fall}`);
});

test("with everything packed, Finish just leaves", async () => {
  await mv.checkOut(store, tent, { event: "Fall Camp", reservation_id: fall });
  await mv.checkOut(store, tarp, { event: "Fall Camp", reservation_id: fall });
  await mv.checkOut(store, tent2, { event: "Fall Camp", reservation_id: fall });
  renderInShell(<Scan store={store} native />);
  expect(remaining()).toHaveTextContent("Everything is packed.");
  await user.click(screen.getByRole("button", { name: "Finish" }));
  expect(location.pathname).toBe(`/events/${fall}`);
});
