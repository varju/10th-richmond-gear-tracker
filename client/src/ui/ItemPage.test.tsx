import { act as reactAct, cleanup, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { IDBFactory } from "fake-indexeddb";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import * as act from "../lib/actions";
import type { ServerEvent } from "../lib/api";
import { DAY_MS } from "../lib/clock";
import { categoriesOf, currentCode, generics, item, nameOf, unitsOf } from "../lib/inventory";
import * as mv from "../lib/movement";
import * as notes from "../lib/notes";
import { checkOutUnplanned } from "../lib/unplannedTestKit";
import * as rep from "../lib/repairs";
import * as res from "../lib/reservations";
import { openDb } from "../lib/db";
import { navigate } from "../lib/router";
import { Store } from "../lib/store";
import { SESSION_MS } from "../lib/session";
import { unsaved } from "../lib/unsaved";
import { openStore } from "./codeTestKit";
import { ItemPage } from "./ItemPage";
import { LeaveDialog } from "./LeaveDialog";
import { alice, carol, eventStrip, renderInShell, seedUsers, inSession } from "./moveTestKit";

// Movement from the item page, for gear with no sticker (FR-OUT-02, FR-OUT-07), and the item's history.
let store: Store;
let tent: string;
const onTent = () => ({ entity_type: "item", entity_id: tent });

beforeEach(async () => {
  store = await openStore();
  await seedUsers(store, [alice, carol]);
  tent = await act.createItem(store, { name: "Tent 1" });
  navigate(`/items/${tent}`);
});

afterEach(() => unsaved.cancel());

const user = userEvent.setup();
const dialog = () => screen.findByRole("alertdialog");
const withDialog = () =>
  renderInShell(
    <>
      <ItemPage store={store} id={tent} />
      <LeaveDialog />
    </>,
  );

const actions = () => screen.getByText("Add QR code").closest(".actions")!;
// History folds its heading into a <summary>; its count makes the name inexact.
const section = (name: string) => {
  const heading = screen.getByRole("heading", { name: new RegExp(`^${name}(?: ·|$)`) });
  return (heading.closest("summary") ?? heading).nextElementSibling!;
};
const historyList = () =>
  screen
    .getByRole("heading", { name: /^History(?: ·|$)/ })
    .closest("details")!
    .querySelector("ol.history") as HTMLElement;

/** A field of the tent that another phone changed, as a sync brings it in. */
const changedElsewhere = (field: string, value: unknown, old: unknown): ServerEvent => ({
  id: "01000000000000000000000001",
  entity_type: "item",
  entity_id: tent,
  type: "field_changed",
  actor_id: "carol",
  device_id: "phone-b",
  device_seq: 1,
  occurred_at: 1_756_684_860_000,
  clock_offset: 0,
  effective_at: 1_756_684_860_000,
  received_at: 1_756_684_860_000,
  seq: 1,
  payload: { field, value, old },
});

test("a check-out from the page moves at once when no session is running, then asks the event above the actions (FR-OUT-05, FR-OUT-38)", async () => {
  await store.setMeta({ session_event: "Spring camp", session_event_at: store.now() - SESSION_MS });
  renderInShell(<ItemPage store={store} id={tent} />);
  // The move will wait for the question, so no hint names an event.
  expect(actions().querySelector(".event-hint")).toBeNull();
  expect(screen.queryByRole("region", { name: "Which event" })).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Check out" }));
  await screen.findByText("Checked out · Tent 1");
  const [out] = store.pending.filter((e) => e.type === "checked_out");
  expect(out!.payload).toEqual({ holder_id: "alice", event: null, reservation_id: null });

  const ask = await eventStrip();
  expect(actions()).toContainElement(ask);
  expect(ask.compareDocumentPosition(screen.getByRole("button", { name: "Return" }))).toBe(
    Node.DOCUMENT_POSITION_FOLLOWING,
  );
  await user.click(within(ask).getByRole("button", { name: /Spring camp/ }));
  await waitFor(() => expect(screen.queryByRole("region", { name: "Which event" })).not.toBeInTheDocument());
  expect(item(store.state, tent)?.movement).toMatchObject({ id: out!.id, event: "Spring camp" });
});

test("the strip ignores taps for a moment after it appears, so a quick second tap is not an answer", async () => {
  renderInShell(<ItemPage store={store} id={tent} />);
  await user.click(screen.getByRole("button", { name: "Check out" }));
  await screen.findByText("Checked out · Tent 1");
  await user.click(
    within(screen.getByRole("region", { name: "Which event" })).getByRole("button", { name: "No event" }),
  );
  expect(mv.waitingMoves(store)).toHaveLength(1);
  await user.click(within(await eventStrip()).getByRole("button", { name: "No event" }));
  await waitFor(() => expect(mv.waitingMoves(store)).toEqual([]));
});

test("Return undoes a wrong first check-out, and the question goes with it", async () => {
  renderInShell(<ItemPage store={store} id={tent} />);
  await user.click(screen.getByRole("button", { name: "Check out" }));
  await eventStrip();
  await waitFor(() => expect(screen.getByRole("button", { name: "Return" })).toBeEnabled(), { timeout: 3000 });
  await user.click(screen.getByRole("button", { name: "Return" }));
  await waitFor(() => expect(screen.queryByRole("region", { name: "Which event" })).not.toBeInTheDocument());
  expect(store.meta.session_waiting).toBeUndefined();
});

test("the strip survives leaving the page and a restart", async () => {
  const factory = new IDBFactory();
  const first = await Store.open(await openDb("restart", factory), store.now);
  await first.setMeta({ user: alice });
  const stove = await act.createItem(first, { name: "Stove" });
  await mv.checkOut(first, stove, { waits: true });
  renderInShell(<ItemPage store={first} id={stove} />);
  expect(screen.getByRole("region", { name: "Which event" })).toBeInTheDocument();
  cleanup();
  const restarted = await Store.open(await openDb("restart", factory), store.now);
  renderInShell(<ItemPage store={restarted} id={stove} />);
  expect(screen.getByRole("region", { name: "Which event" })).toBeInTheDocument();
});

test("Check out from the page records the session event and syncs (FR-OUT-02)", async () => {
  await inSession(store, "Spring camp");
  renderInShell(<ItemPage store={store} id={tent} />);
  expect(actions()).toHaveTextContent("Event: Spring camp");

  await user.click(screen.getByRole("button", { name: "Check out" }));
  expect(await screen.findByText("Checked out · Tent 1")).toHaveAttribute("role", "status");
  expect(store.pending.filter((e) => e.type === "checked_out").map((e) => e.payload)).toEqual([
    { holder_id: "alice", event: "Spring camp", reservation_id: expect.any(String) },
  ]);
  expect(screen.getByText("Out · Alice")).toBeInTheDocument();

  // Now it is out and mine: Return, no transfer.
  expect(screen.getByRole("button", { name: "Return" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Check out" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Take over" })).not.toBeInTheDocument();
});

test("after Check out the page says who has it until it is returned (FR-OUT-54)", async () => {
  await inSession(store, "Spring camp");
  renderInShell(<ItemPage store={store} id={tent} />);
  expect(document.querySelector(".held")).toBeNull();

  await user.click(screen.getByRole("button", { name: "Check out" }));
  await screen.findByText("Checked out · Tent 1");
  expect(document.querySelector(".held")).toHaveTextContent(/^You have this/);

  await waitFor(() => expect(screen.getByRole("button", { name: "Return" })).toBeEnabled(), { timeout: 3000 });
  await user.click(screen.getByRole("button", { name: "Return" }));
  await waitFor(() => expect(item(store.state, tent)?.status).toBe("in"));
  expect(document.querySelector(".held")).toBeNull();
});

test("an item out with someone else says so under its name; a missing one does not (FR-OUT-54)", async () => {
  await mv.checkOut(store, tent, {});
  await store.setMeta({ user: carol });
  renderInShell(<ItemPage store={store} id={tent} />);
  expect(document.querySelector(".held")).toHaveTextContent(/^Out with Alice/);
  expect(document.querySelector(".item-title")!.nextElementSibling).toBe(document.querySelector(".held"));
  cleanup();

  await act.markMissing(store, tent);
  renderInShell(<ItemPage store={store} id={tent} />);
  expect(document.querySelector(".held")).toBeNull();
});

test("someone else's gear can be checked in or taken over, neither the default (FR-OUT-07, FR-OUT-12)", async () => {
  await mv.checkOut(store, tent, { event: "Spring camp" });
  await store.setMeta({ user: carol });
  renderInShell(<ItemPage store={store} id={tent} />);
  expect(screen.getByRole("button", { name: "Take over" })).not.toHaveClass("primary");
  expect(screen.getByRole("button", { name: "Return" })).not.toHaveClass("primary");

  await user.click(screen.getByRole("button", { name: "Return" }));
  expect(await screen.findByText("Returned · Tent 1")).toHaveAttribute("role", "status");
  expect(item(store.state, tent)?.status).toBe("in");
});

test("gear out longer than the group's period is flagged (FR-OUT-14)", async () => {
  await act.setGroup(store, { name: "10th", overdue_days: 1 });
  await mv.checkOut(store, tent, {});
  const since = item(store.state, tent)!.since!;
  renderInShell(<ItemPage store={store} id={tent} />, () => since + 2 * DAY_MS);
  expect(screen.getByText("Out · Alice · Overdue")).toBeInTheDocument();
});

test("a retired item has no movement buttons", async () => {
  await act.retireItem(store, tent);
  renderInShell(<ItemPage store={store} id={tent} />);
  expect(screen.queryByRole("button", { name: "Check out" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Return" })).not.toBeInTheDocument();
  expect(screen.getByText("Retired. Cannot be checked out.")).toBeInTheDocument();
});

test("history lists movements and notes together, newest first (FR-INV-09)", async () => {
  const out = await mv.checkOut(store, tent, { event: "Spring camp" });
  await notes.addNote(store, onTent(), "to a patrol", out.id);
  const back = await mv.checkIn(store, tent);
  await notes.addNote(store, onTent(), "muddy", back.id);
  await store.setMeta({ user: carol });
  await mv.checkOut(store, tent);
  await store.setMeta({ user: alice });
  await mv.transfer(store, tent, { event: "Cub camp" });
  await mv.transfer(store, tent, { to: "carol" });
  await notes.addNote(store, onTent(), "pole repaired");
  renderInShell(<ItemPage store={store} id={tent} />);

  const rows = [...historyList().querySelectorAll(":scope > li")];
  expect(rows.map((r) => r.textContent)).toEqual([
    "pole repairedAlice · 2025-08-31 17:00EditDelete",
    "Transferred to Carol by Alice · 2025-08-31 17:00",
    "Transferred to Alice for Cub camp · 2025-08-31 17:00",
    "Checked out by Carol · 2025-08-31 17:00",
    "Returned by Alice · 2025-08-31 17:00muddyAlice · 2025-08-31 17:00EditDelete",
    "Checked out by Alice for Spring camp · 2025-08-31 17:00to a patrolAlice · 2025-08-31 17:00EditDelete",
  ]);
  // No shell api here, so this is what the device knows.
  expect(screen.getByText("Offline: what this device knows, the last 90 days.")).toBeInTheDocument();
});

test("a single item sent home reads Sent home, with the corrected name (FR-OUT-46, FR-OUT-50)", async () => {
  await mv.checkOut(store, tent);
  const sent = await mv.sendItemHome(store, tent, { cleaner: "Smth" });
  await mv.correctCleaner(store, tent, sent.id, "Smith");
  renderInShell(<ItemPage store={store} id={tent} />);

  const rows = [...historyList().querySelectorAll(":scope > li")];
  expect(rows.map((r) => r.textContent)).toEqual([
    "Sent home with Smith by Alice · 2025-08-31 17:00",
    "Checked out by Alice · 2025-08-31 17:00",
  ]);
});

test("a note is corrected in place and the correction is appended (FR-OUT-16)", async () => {
  const note = await notes.addNote(store, onTent(), "handed to a Scout");
  renderInShell(<ItemPage store={store} id={tent} />);
  await user.click(screen.getByText(/^History/));
  const timeline = historyList();
  expect(timeline).toHaveTextContent("handed to a Scout");

  await user.click(within(timeline).getByRole("button", { name: "Edit" }));
  await user.clear(screen.getByLabelText("Note text"));
  await user.type(screen.getByLabelText("Note text"), "handed to a Scout for the weekend");
  await user.click(screen.getByRole("button", { name: "Save" }));

  expect(await screen.findByText("handed to a Scout for the weekend")).toBeInTheDocument();
  expect(store.pending.at(-1)).toMatchObject({
    type: "note_corrected",
    payload: { note_id: note.id, text: "handed to a Scout for the weekend" },
  });
});

test("a note is deleted after a second tap, and the log keeps it (FR-OUT-21)", async () => {
  const note = await notes.addNote(store, onTent(), "handed to a Scout");
  renderInShell(<ItemPage store={store} id={tent} />);
  await user.click(screen.getByText(/^History/));
  await user.click(screen.getByRole("button", { name: "Delete “handed to a Scout”" }));
  expect(screen.getByRole("button", { name: "Really delete “handed to a Scout”?" })).toBeInTheDocument();

  await user.click(screen.getByRole("button", { name: "Really delete “handed to a Scout”?" }));
  await waitFor(() => expect(screen.queryByText("handed to a Scout")).not.toBeInTheDocument());
  expect(store.pending.at(-1)).toMatchObject({ type: "note_deleted", payload: { note_id: note.id } });
});

test("an item has no way to add a note", async () => {
  renderInShell(<ItemPage store={store} id={tent} />);
  await user.click(screen.getByText(/^History/));
  expect(screen.queryByRole("button", { name: "Add note" })).not.toBeInTheDocument();
});

test("a fault reported from the page raises a ticket, which flags the item (FR-REP-01, FR-REP-05)", async () => {
  renderInShell(<ItemPage store={store} id={tent} />);
  expect(screen.queryByRole("note")).not.toBeInTheDocument();
  // One Report a problem on the page, under Repairs; the move buttons do not offer another.
  await user.click(screen.getByRole("button", { name: "Report a problem" }));
  await user.type(screen.getByLabelText("Problem"), "zipper broken");
  await user.click(screen.getByRole("button", { name: "Save" }));

  // Once at the top of the page, once beside the movement buttons (FR-REP-05).
  const notes = await screen.findAllByRole("note");
  expect(notes.map((n) => n.textContent)).toEqual(["Needs repair · zipper broken", "Needs repair · zipper broken"]);
  expect(store.pending.at(-1)).toMatchObject({
    entity_type: "repair",
    type: "created",
    payload: { item_id: tent, description: "zipper broken" },
  });
  // The ticket is listed on the item, and opens.
  await user.click(screen.getByRole("link", { name: /Open · zipper broken/ }));
  expect(location.pathname).toMatch(/^\/repairs\//);
});

test("closed tickets stay on the item, after the open ones (FR-REP-04)", async () => {
  const old = await rep.raiseTicket(store, tent, "pole bent");
  await rep.setRepairState(store, old, "resolved");
  await rep.raiseTicket(store, tent, "zipper broken");
  renderInShell(<ItemPage store={store} id={tent} />);
  const rows = [...(section("Repairs") as HTMLElement).querySelectorAll("li")].map((li) => li.textContent);
  // T0 is UTC midnight of 2025-09-01, which is still 2025-08-31 evening in Vancouver (NFR-DATA-12).
  expect(rows).toEqual(["Open · zipper broken · 2025-08-31", "Resolved · pole bent · 2025-08-31"]);
  expect(screen.getAllByRole("note").map((n) => n.textContent)).toEqual([
    "Needs repair · zipper broken",
    "Needs repair · zipper broken",
  ]);
});

test("marking an item missing takes one tap from Edit, and flags it without moving it (FR-INV-19)", async () => {
  await mv.checkOut(store, tent);
  renderInShell(<ItemPage store={store} id={tent} />);
  await user.click(screen.getByRole("button", { name: "Edit" }));
  await user.click(screen.getByRole("button", { name: "Mark missing" }));

  // Marking it leaves Edit, so the badge shows straight away.
  expect(await screen.findByText("Missing", { selector: ".badge" })).toBeInTheDocument();
  expect(screen.getByRole("note")).toHaveTextContent("Missing. Scanning it or returning it clears this.");
  expect(item(store.state, tent)).toMatchObject({ status: "out", missing: true });
  expect(store.pending.at(-1)).toMatchObject({
    type: "field_changed",
    payload: { field: "missing", value: true, old: null },
  });

  // Already missing: Edit does not offer it again.
  await user.click(screen.getByRole("button", { name: "Edit" }));
  expect(screen.queryByRole("button", { name: "Mark missing" })).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Cancel" }));

  // Returning it clears the mark (FR-INV-19).
  await user.click(screen.getByRole("button", { name: "Return" }));
  await waitFor(() => expect(screen.queryByRole("note")).not.toBeInTheDocument());
  expect(item(store.state, tent)).toMatchObject({ status: "in", missing: false });
});

test("Details counts the item's QR codes (FR-TAG-20)", async () => {
  renderInShell(<ItemPage store={store} id={tent} />);
  await user.click(screen.getByText("Details"));
  expect(screen.getByText("QR codes").nextElementSibling).toHaveTextContent("None");

  await act.bindCode(store, "AAAAAAAAAA", tent);
  await act.bindCode(store, "BBBBBBBBBB", tent);
  await waitFor(() => expect(screen.getByText("QR codes").nextElementSibling).toHaveTextContent("2"));
  expect(screen.getByRole("button", { name: "Add QR code" })).toBeInTheDocument();
});

test("Add QR code goes straight to the scanner while the item has none, and asks once it has one (FR-TAG-21)", async () => {
  renderInShell(<ItemPage store={store} id={tent} />);
  await user.click(screen.getByRole("link", { name: "Add QR code" }));
  expect(location.pathname + location.search).toBe(`/scan?for=${tent}`);

  navigate(`/items/${tent}`);
  await act.bindCode(store, "AAAAAAAAAA", tent);
  await user.click(await screen.findByRole("button", { name: "Add QR code" }));
  expect(location.pathname).toBe(`/items/${tent}`);
  await user.click(screen.getByRole("button", { name: /Already has a QR code/ }));
  expect(location.pathname + location.search).toBe(`/scan?for=${tent}`);
});

test("?edit=1 opens the form straight away, and saving drops it from the URL", async () => {
  navigate(`/items/${tent}?edit=1`);
  renderInShell(<ItemPage store={store} id={tent} />);
  expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("Edit item");
  await user.click(screen.getByRole("button", { name: "Cancel" }));
  expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("Item");
  expect(location.search).toBe("");
});

test("ticking two categories on the edit form records both and the page shows them (FR-SET-07)", async () => {
  const camp = await act.createCategory(store, "Camp kitchen");
  const cold = await act.createCategory(store, "Cold weather");
  renderInShell(<ItemPage store={store} id={tent} />);
  await user.click(screen.getByRole("button", { name: "Edit" }));
  await user.click(screen.getByText(/^Categories ·/));
  await user.click(screen.getByLabelText("Camp kitchen"));
  await user.click(screen.getByLabelText("Cold weather"));
  await user.click(screen.getByRole("button", { name: "Save" }));

  const categoryEvents = () =>
    store.pending.filter((e) => e.type === "field_changed" && e.payload.field === "category_ids").map((e) => e.payload);
  await waitFor(() =>
    expect(categoryEvents()).toEqual([
      { field: "category_ids", value: [camp, cold], old: [], added: [camp, cold], removed: [] },
    ]),
  );
  expect(await screen.findByText("Categories")).toBeInTheDocument();
  expect(screen.getByText("Camp kitchen, Cold weather")).toBeInTheDocument();
});

test("a category another phone added while the edit form was open stays (FR-SET-07)", async () => {
  const camp = await act.createCategory(store, "Camp kitchen");
  const cold = await act.createCategory(store, "Cold weather");
  renderInShell(<ItemPage store={store} id={tent} />);
  await user.click(screen.getByRole("button", { name: "Edit" }));
  await user.click(screen.getByText(/^Categories ·/));
  await reactAct(() => act.updateItem(store, tent, { category_ids: [cold] }));
  await user.click(screen.getByLabelText("Camp kitchen"));
  await user.click(screen.getByRole("button", { name: "Save" }));

  await waitFor(() => expect(categoriesOf(store.state, item(store.state, tent)!)).toEqual([camp, cold]));
  expect(await screen.findByText("Camp kitchen, Cold weather")).toBeInTheDocument();
});

test("cancelling an edit with changes asks; Save keeps them", async () => {
  withDialog();
  await user.click(screen.getByRole("button", { name: "Edit" }));
  await user.click(screen.getByRole("button", { name: "Cancel" }));
  expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
  expect(screen.getByRole("heading", { name: "Tent 1" })).toBeInTheDocument();

  await user.click(screen.getByRole("button", { name: "Edit" }));
  await user.type(screen.getByLabelText("Name"), " (green)");
  await user.click(screen.getByRole("button", { name: "Cancel" }));
  await user.click(within(await dialog()).getByRole("button", { name: "Save" }));
  expect(await screen.findByRole("heading", { name: "Tent 1 (green)" })).toBeInTheDocument();
  expect(item(store.state, tent)?.name).toBe("Tent 1 (green)");
});

test("cancelling an edit with changes asks; Discard drops them", async () => {
  withDialog();
  await user.click(screen.getByRole("button", { name: "Edit" }));
  await user.type(screen.getByLabelText("Name"), " (green)");
  await user.click(screen.getByRole("button", { name: "Cancel" }));
  await user.click(within(await dialog()).getByRole("button", { name: "Discard" }));
  expect(await screen.findByRole("heading", { name: "Tent 1" })).toBeInTheDocument();
  expect(item(store.state, tent)?.name).toBe("Tent 1");
});

test("an edit records only what was changed, so a shelf moved on another phone meanwhile stays", async () => {
  await act.updateItem(store, tent, { sub_location: "Shelf 1" });
  renderInShell(<ItemPage store={store} id={tent} />);
  await user.click(screen.getByRole("button", { name: "Edit" }));
  await user.type(screen.getByLabelText("Description"), "Poles in the bag");
  await store.receive([changedElsewhere("sub_location", "Shelf 2", "Shelf 1")], 1);
  const before = store.pending.length;
  await user.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("Item"));
  expect(store.pending.slice(before).map((e) => e.payload.field)).toEqual(["description"]);
  expect(item(store.state, tent)?.sub_location).toBe("Shelf 2");
  expect(item(store.state, tent)?.description).toBe("Poles in the bag");
});

test("leaving an unchanged edit does not ask, even after another phone's change redraws it", async () => {
  const camp = await act.createCategory(store, "Camp kitchen");
  await act.updateItem(store, tent, { category_ids: [camp], empty_weight: { value: 18, unit: "lb" } });
  withDialog();
  await user.click(screen.getByRole("button", { name: "Edit" }));
  await store.receive([changedElsewhere("description", "Poles in the bag", null)], 1);
  await user.click(screen.getByRole("button", { name: "Cancel" }));
  expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
  expect(screen.getByRole("heading", { name: "Tent 1" })).toBeInTheDocument();
});

test("a half-typed problem asks on Back; Save records it", async () => {
  withDialog();
  await user.click(screen.getByRole("button", { name: "Report a problem" }));
  await user.type(screen.getByLabelText("Problem"), "pole bent");
  await user.click(screen.getByRole("button", { name: "Back" }));
  await user.click(within(await dialog()).getByRole("button", { name: "Save" }));
  await waitFor(() =>
    expect(store.pending.filter((e) => e.entity_type === "repair").map((e) => e.payload.description)).toEqual([
      "pole bent",
    ]),
  );
  await waitFor(() => expect(location.pathname).toBe("/"));
});

test("a found report shows on the item until someone resolves it (FR-PUB-03)", async () => {
  const T0 = 1_756_684_800_000;
  await store.receive(
    [
      {
        id: "01000000000000000000000001",
        entity_type: "found_report",
        entity_id: "01000000000000000000000001",
        type: "created",
        actor_id: "public",
        device_id: "server",
        device_seq: 1,
        occurred_at: T0,
        clock_offset: 0,
        effective_at: T0,
        received_at: T0,
        seq: 1,
        payload: { code: "AAAAAAAAAA", item_id: tent, note: "by the gate", contact: "" },
      },
    ],
    1,
  );
  renderInShell(<ItemPage store={store} id={tent} />);
  const notice = screen.getByRole("note");
  expect(notice).toHaveTextContent("Reported found · by the gate");

  await user.click(within(notice).getByRole("button", { name: "Resolve" }));
  await waitFor(() => expect(screen.queryByRole("note")).not.toBeInTheDocument());
  expect(store.pending.at(-1)).toMatchObject({
    entity_type: "found_report",
    type: "field_changed",
    payload: { field: "resolved", value: true },
  });
});

test("a live reservation naming the item shows under Status, each a link (FR-INV-37)", async () => {
  const T0 = 1_756_684_800_000; // 2025-09-01
  const r = await res.createReservation(store, {
    event: "Fall Camp",
    starts: "2026-10-02",
    ends: "2026-10-04",
    items: [tent],
    generics: [],
  });
  renderInShell(<ItemPage store={store} id={tent} />, () => T0);
  const line = screen.getByRole("link", { name: "Fall Camp · 2026-10-02 – 2026-10-04" });
  expect(line.closest("dl")).toBe(screen.getByText("Status").closest("dl"));

  await user.click(line);
  expect(location.pathname).toBe(`/events/${r}`);
});

test("nothing shows when there is no live reservation for the item (FR-INV-37)", async () => {
  await res.createReservation(store, {
    event: "Last spring",
    starts: "2020-04-01",
    ends: "2020-04-03",
    items: [tent],
    generics: [],
  });
  renderInShell(<ItemPage store={store} id={tent} />);
  expect(screen.queryByText("Events")).not.toBeInTheDocument();
});

test("the purchase date shows under Details (FR-INV-12)", async () => {
  await act.updateItem(store, tent, { purchase_date: "2024-03-01" });
  renderInShell(<ItemPage store={store} id={tent} />);
  await user.click(screen.getByText("Details"));
  expect(screen.getByText("2024-03-01")).toBeInTheDocument();
});

test("an Admin opens the item's audit log; a User has no link (FR-USR-09)", async () => {
  renderInShell(<ItemPage store={store} id={tent} />);
  expect(screen.queryByRole("heading", { name: /^Changes/ })).not.toBeInTheDocument();
  await user.click(screen.getByRole("link", { name: "Open in audit log" }));
  expect(location.pathname + location.search).toBe(`/settings/audit?item=${tent}`);

  cleanup();
  await store.setMeta({ user: { id: "carol", name: "Carol", role: "user", active: true } });
  renderInShell(<ItemPage store={store} id={tent} />);
  expect(screen.queryByRole("link", { name: "Open in audit log" })).not.toBeInTheDocument();
});

test("an Admin merges a duplicate into the item it doubles, and lands on the survivor (FR-INV-13)", async () => {
  const other = await act.createItem(store, { name: "Tent 1 (again)" });
  navigate(`/items/${other}`);
  renderInShell(<ItemPage store={store} id={other} />);
  await user.click(screen.getByRole("button", { name: "This is a duplicate record…" }));
  expect(screen.getByText(/second record of/)).toBeInTheDocument();
  expect(screen.queryByRole("listitem")).not.toBeInTheDocument();
  await user.type(screen.getByLabelText("Search"), "tent 1");
  await user.click(screen.getByRole("button", { name: /^Tent 1$/ }));
  expect(screen.getByText("Merge Tent 1 (again) into Tent 1?")).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Merge" }));

  await waitFor(() => expect(location.pathname).toBe(`/items/${tent}`));
  expect(item(store.state, other)?.merged_into).toBe(tent);
  expect(store.pending.at(-1)).toMatchObject({ type: "field_changed", payload: { field: "merged_into", value: tent } });
});

test("a merged item's page points at the survivor and offers nothing else", async () => {
  const other = await act.createItem(store, { name: "Tent 1 (again)" });
  await act.mergeItem(store, other, tent);
  renderInShell(<ItemPage store={store} id={other} />);
  expect(screen.getByRole("note")).toHaveTextContent("Merged into Tent 1");
  expect(screen.queryByRole("button", { name: "Check out" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Edit" })).not.toBeInTheDocument();
  await user.click(screen.getByRole("link", { name: "Tent 1" }));
  expect(location.pathname).toBe(`/items/${tent}`);
});

test("the survivor names what was merged into it, and a user sees no merge button", async () => {
  const other = await act.createItem(store, { name: "Tent 1 (again)" });
  await act.mergeItem(store, other, tent);
  await store.setMeta({ user: carol });
  renderInShell(<ItemPage store={store} id={tent} />);
  const line = screen.getByText("Merged from").nextElementSibling as HTMLElement;
  expect(line).toHaveTextContent("Tent 1 (again)");
  // The record it came from is a tap away; only an Admin may put it back (FR-INV-13).
  expect(within(line).queryByRole("button", { name: "Unmerge" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /duplicate record/ })).not.toBeInTheDocument();

  await user.click(within(line).getByRole("link", { name: "Tent 1 (again)" }));
  expect(location.pathname).toBe(`/items/${other}`);
});

test("an Admin undoes a merge from the survivor's own page (FR-INV-13)", async () => {
  const other = await act.createItem(store, { name: "Tent 1 (again)" });
  const third = await act.createItem(store, { name: "Tent 1 (third)" });
  await act.mergeItem(store, other, tent);
  await act.mergeItem(store, third, tent);
  renderInShell(<ItemPage store={store} id={tent} />);
  // One line each, each with its own way back.
  const lines = [...document.querySelectorAll(".merged-line")] as HTMLElement[];
  expect(lines.map((l) => l.textContent)).toEqual(["Tent 1 (again)Unmerge", "Tent 1 (third)Unmerge"]);

  await user.click(within(lines[0]!).getByRole("button", { name: "Unmerge" }));
  await waitFor(() => expect(item(store.state, other)?.merged_into).toBeNull());
  expect(item(store.state, third)?.merged_into).toBe(tent);
  expect(document.querySelectorAll(".merged-line")).toHaveLength(1);
});

test("two of the same gear are grouped under one name, and both stay (FR-INV-30)", async () => {
  const other = await act.createItem(store, { name: "Tent 2" });
  await act.bindCode(store, "ABCDEFGH23", tent);
  await store.setMeta({ user: carol });
  renderInShell(<ItemPage store={store} id={tent} />);

  // Grouping is an edit, so a user may do it; merging is still an Admin's (FR-INV-13, FR-INV-30).
  expect(screen.queryByRole("button", { name: /duplicate record/ })).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Group with another item…" }));
  await user.type(screen.getByLabelText("Search"), "tent");
  await user.click(screen.getByRole("button", { name: /^Tent 2/ }));
  expect(screen.getByText("Tent 2 becomes a name for both, and each becomes one of them.")).toBeInTheDocument();
  expect(screen.getByLabelText("The other one’s number")).toHaveValue("1");
  expect(screen.getByLabelText("This one’s number")).toHaveValue("2");
  await user.click(screen.getByRole("button", { name: "Group" }));

  // One field at a time, and the name it no longer needs goes last. Wait for that.
  await waitFor(() => expect(item(store.state, tent)?.name).toBeNull());
  const generic = generics(store.state)[0]!;
  expect(generic.name).toBe("Tent 2");
  expect(nameOf(store.state, other)).toBe("Tent 2 #1");
  expect(nameOf(store.state, tent)).toBe("Tent 2 #2");
  // Neither is hidden, and the sticker stays where it was.
  expect(item(store.state, tent)?.merged_into).toBeUndefined();
  expect(unitsOf(store.state, generic.id)).toHaveLength(2);
  expect(currentCode(store.state, tent)?.id).toBe("ABCDEFGH23");
});

test("the group picker lists name matches above description matches (FR-INV-81)", async () => {
  await act.createGeneric(store, { name: "Stove kit", description: "tent pegs" });
  await act.createItem(store, { name: "Tent 2" });
  renderInShell(<ItemPage store={store} id={tent} />);

  await user.click(screen.getByRole("button", { name: "Group with another item…" }));
  await user.type(screen.getByLabelText("Search"), "tent");
  const named = screen.getByRole("button", { name: /^Tent 2/ });
  const described = screen.getByRole("button", { name: /^Stove kit/ });
  expect(named.compareDocumentPosition(described) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
});

test("grouping with a generic joins the one already there (FR-INV-30)", async () => {
  const tents = await act.createGeneric(store, { name: "4-person tent" });
  await act.addUnit(store, tents);
  renderInShell(<ItemPage store={store} id={tent} />);

  await user.click(screen.getByRole("button", { name: "Group with another item…" }));
  await user.type(screen.getByLabelText("Search"), "tent");
  await user.click(screen.getByRole("button", { name: "4-person tent 1 unit" }));
  expect(screen.getByText("Tent 1 becomes one of 4-person tent.")).toBeInTheDocument();
  // No second number to confirm: the generic is already named.
  expect(screen.queryByLabelText("The other one’s number")).not.toBeInTheDocument();
  expect(screen.getByLabelText("This one’s number")).toHaveValue("2");
  await user.click(screen.getByRole("button", { name: "Group" }));

  await waitFor(() => expect(item(store.state, tent)?.name).toBeNull());
  expect(nameOf(store.state, tent)).toBe("4-person tent #2");
  expect(generics(store.state)).toHaveLength(1);
});

test("a generic with one unit becomes a single item again, in one tap (FR-INV-33)", async () => {
  const tents = await act.createGeneric(store, { name: "4-person tent", description: "green" });
  const unit = await act.addUnit(store, tents);
  await act.updateUnit(store, unit, { nickname: "patched fly" });
  navigate(`/items/${tents}`);
  renderInShell(<ItemPage store={store} id={tents} />);

  await user.click(screen.getByRole("button", { name: "Make this a single item" }));

  await waitFor(() => expect(location.pathname).toBe(`/items/${unit}`));
  expect(item(store.state, unit)).toMatchObject({
    name: "4-person tent",
    description: "green · patched fly",
    parent_id: null,
    number: null,
    nickname: null,
  });
  expect(item(store.state, tents)?.merged_into).toBe(unit);
});

test("making a generic single is offered with no units, or exactly one that is in (FR-INV-33, FR-INV-39)", async () => {
  const tents = await act.createGeneric(store, { name: "4-person tent" });
  navigate(`/items/${tents}`);
  renderInShell(<ItemPage store={store} id={tents} />);
  const makeSingleBtn = () => screen.queryByRole("button", { name: "Make this a single item" });
  // No units at all: nothing to fall back on, so a fresh item is offered instead (FR-INV-39).
  await waitFor(() => expect(makeSingleBtn()).toBeInTheDocument());

  const u1 = await act.addUnit(store, tents);
  await waitFor(() => expect(makeSingleBtn()).toBeInTheDocument());

  // A second unit takes the choice away; there is no longer one to fall back to.
  const u2 = await act.addUnit(store, tents);
  await waitFor(() => expect(makeSingleBtn()).not.toBeInTheDocument());

  await act.deleteItem(store, u1);
  await waitFor(() => expect(makeSingleBtn()).toBeInTheDocument());

  // Out from under someone is not reshaped.
  await mv.checkOut(store, u2, { event: "Fall Camp" });
  await waitFor(() => expect(makeSingleBtn()).not.toBeInTheDocument());
});

test("a generic with no units becomes a fresh single item, folding the generic into it (FR-INV-39)", async () => {
  const tents = await act.createGeneric(store, { name: "4-person tent", description: "green" });
  navigate(`/items/${tents}`);
  renderInShell(<ItemPage store={store} id={tents} />);

  await user.click(screen.getByRole("button", { name: "Make this a single item" }));

  await waitFor(() => expect(location.pathname).not.toBe(`/items/${tents}`));
  const newId = location.pathname.split("/").at(-1)!;
  expect(item(store.state, newId)).toMatchObject({ name: "4-person tent", description: "green" });
  expect(item(store.state, newId)?.generic).toBeFalsy();
  expect(item(store.state, newId)?.parent_id).toBeFalsy();
  expect(item(store.state, tents)?.merged_into).toBe(newId);
});

test("a generic with no units becomes a counted pool, folding the generic into it (FR-INV-40)", async () => {
  const tents = await act.createGeneric(store, { name: "4-person tent", description: "green" });
  navigate(`/items/${tents}`);
  renderInShell(<ItemPage store={store} id={tents} />);

  const quantity = screen.getByLabelText("How many");
  await user.clear(quantity);
  await user.type(quantity, "6");
  await user.click(screen.getByRole("button", { name: "Make this a counted stack…" }));
  await user.click(screen.getByRole("button", { name: "Really make it a counted stack?" }));

  await waitFor(() => expect(location.pathname).not.toBe(`/items/${tents}`));
  const poolId = location.pathname.split("/").at(-1)!;
  expect(item(store.state, poolId)).toMatchObject({ name: "4-person tent", pool: true, pool_in: 6 });
  expect(item(store.state, tents)?.merged_into).toBe(poolId);
});

test("a generic whose units are unused becomes a counted stack of that many (FR-INV-40)", async () => {
  const tents = await act.createGeneric(store, { name: "4-person tent" });
  const units = await act.addUnits(store, tents, 3);
  navigate(`/items/${tents}`);
  renderInShell(<ItemPage store={store} id={tents} />);

  expect(screen.getByLabelText("How many")).toHaveValue(3);
  await user.click(screen.getByRole("button", { name: "Make this a counted stack…" }));
  await user.click(screen.getByRole("button", { name: "Really make it a counted stack?" }));

  await waitFor(() => expect(location.pathname).not.toBe(`/items/${tents}`));
  const poolId = location.pathname.split("/").at(-1)!;
  expect(item(store.state, poolId)).toMatchObject({ pool: true, pool_in: 3 });
  for (const u of units) expect(item(store.state, u)?.merged_into).toBe(poolId);
});

test("a generic with a used unit offers neither conversion and says why (FR-INV-33, FR-INV-39, FR-INV-40, FR-INV-86)", async () => {
  const tents = await act.createGeneric(store, { name: "4-person tent" });
  const first = await act.addUnit(store, tents);
  await act.addUnit(store, tents);
  await act.bindCode(store, "AAAAAAAAAA", first);
  navigate(`/items/${tents}`);
  renderInShell(<ItemPage store={store} id={tents} />);

  expect(screen.queryByRole("button", { name: "Make this a single item" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Make this a counted stack…" })).not.toBeInTheDocument();
  expect(screen.getByText("Cannot make a counted stack: #1 has a code.")).toBeInTheDocument();
});

test("a group of two needs two different numbers (FR-INV-23, FR-INV-30)", async () => {
  await act.createItem(store, { name: "Tent 2" });
  renderInShell(<ItemPage store={store} id={tent} />);
  await user.click(screen.getByRole("button", { name: "Group with another item…" }));
  await user.type(screen.getByLabelText("Search"), "tent");
  await user.click(screen.getByRole("button", { name: /^Tent 2/ }));
  await user.clear(screen.getByLabelText("This one’s number"));
  await user.type(screen.getByLabelText("This one’s number"), "1");
  await user.click(screen.getByRole("button", { name: "Group" }));

  expect(await screen.findByRole("alert")).toHaveTextContent("the two need different numbers");
  // Nothing was written, so neither item moved.
  expect(generics(store.state)).toEqual([]);
  expect(item(store.state, tent)?.parent_id).toBeUndefined();
});

test("an Admin deletes a record made in error, in two taps from Edit (FR-INV-32)", async () => {
  // Arrived from a filtered inventory list, the way ItemList's row link does.
  navigate("/items?status=in");
  navigate(`/items/${tent}`);
  renderInShell(<ItemPage store={store} id={tent} />);
  await user.click(screen.getByRole("button", { name: "Edit" }));
  await user.click(screen.getByRole("button", { name: "Delete for good…" }));
  expect(item(store.state, tent)?.deleted).toBeUndefined();

  await user.click(screen.getByRole("button", { name: "Really delete? This cannot be undone" }));
  await waitFor(() => expect(location.pathname + location.search).toBe("/items?status=in"));
  expect(item(store.state, tent)?.deleted).toBe(true);
  expect(store.pending.at(-1)).toMatchObject({ type: "field_changed", payload: { field: "deleted", value: true } });
});

test("a deleted item's page says so and offers nothing (FR-INV-32)", async () => {
  await act.deleteItem(store, tent);
  renderInShell(<ItemPage store={store} id={tent} />);
  expect(screen.getByRole("heading", { level: 2 })).toHaveTextContent("Tent 1");
  expect(screen.getByText("Deleted", { selector: ".badge" })).toBeInTheDocument();
  expect(screen.getByRole("note")).toHaveTextContent("This item was deleted.");
  expect(screen.queryByRole("button", { name: "Edit" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Check out" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Delete for good…" })).not.toBeInTheDocument();
});

test("only an Admin may delete, and only an item that is in (FR-INV-32)", async () => {
  await mv.checkOut(store, tent, {});
  const { unmount } = renderInShell(<ItemPage store={store} id={tent} />);
  await user.click(screen.getByRole("button", { name: "Edit" }));
  expect(screen.queryByRole("button", { name: "Delete for good…" })).not.toBeInTheDocument();
  unmount();

  await mv.checkIn(store, tent, {});
  await store.setMeta({ user: carol });
  renderInShell(<ItemPage store={store} id={tent} />);
  await user.click(screen.getByRole("button", { name: "Edit" }));
  expect(screen.queryByRole("button", { name: "Delete for good…" })).not.toBeInTheDocument();
});

test("a stack with a missing count cannot be deleted until it is settled (FR-INV-32, FR-INV-46)", async () => {
  const pegs = await act.createPool(store, { name: "Pegs" }, 10);
  navigate(`/items/${pegs}?edit=1`);
  const { unmount } = renderInShell(<ItemPage store={store} id={pegs} />);
  expect(screen.getByRole("button", { name: "Delete for good…" })).toBeInTheDocument();
  unmount();

  await mv.checkOutPool(store, pegs, { count: 1 });
  await mv.markPoolMissing(store, pegs, { count: 1 });
  renderInShell(<ItemPage store={store} id={pegs} />);
  expect(screen.queryByRole("button", { name: "Delete for good…" })).not.toBeInTheDocument();
  expect(screen.getByText("Cannot delete: mark it found or write it off first.")).toBeInTheDocument();
});

test("a stack with gear out offers no delete until it is back (FR-INV-32)", async () => {
  const pegs = await act.createPool(store, { name: "Pegs" }, 10);
  await mv.checkOutPool(store, pegs, { count: 2 });
  navigate(`/items/${pegs}?edit=1`);
  const { unmount } = renderInShell(<ItemPage store={store} id={pegs} />);
  expect(screen.queryByRole("button", { name: "Delete for good…" })).not.toBeInTheDocument();
  expect(screen.getByText("Cannot delete: return it first.")).toBeInTheDocument();
  unmount();

  await mv.checkInPool(store, pegs, { count: 2 });
  renderInShell(<ItemPage store={store} id={pegs} />);
  expect(screen.getByRole("button", { name: "Delete for good…" })).toBeInTheDocument();
});

test("the item page corrects the event it is out under, appended, offline (FR-OUT-41, FR-RES-27)", async () => {
  await res.createReservation(store, {
    event: "Fall camp",
    starts: "2026-11-01",
    ends: "2026-11-02",
    items: [],
    generics: [],
  });
  const out = await checkOutUnplanned(store, tent, "Spring camp");
  renderInShell(<ItemPage store={store} id={tent} />);
  expect(screen.getByText("Event").nextElementSibling).toHaveTextContent("Spring camp");

  await user.click(screen.getByRole("button", { name: "Change event" }));
  const picker = await screen.findByRole("region", { name: "Correct event" });
  await user.type(within(picker).getByLabelText("Event"), "fall");
  await user.click(within(picker).getByRole("button", { name: /Fall camp.*Used before/ }));
  expect(await screen.findByRole("button", { name: "Change event" })).toBeInTheDocument();
  expect(location.search).toBe("");
  expect(screen.getByText("Event").nextElementSibling).toHaveTextContent("Fall camp");

  await user.click(screen.getByRole("button", { name: "Change event" }));
  await user.click(
    within(await screen.findByRole("region", { name: "Correct event" })).getByRole("button", { name: "No event" }),
  );
  await screen.findByRole("button", { name: "Change event" });
  expect(store.pending.filter((e) => e.type === "event_corrected").map((e) => e.payload)).toEqual([
    { movement_id: out.id, event: "Fall camp", reservation_id: null },
    { movement_id: out.id, event: null, reservation_id: null },
  ]);
  expect(store.pending.find((e) => e.id === out.id)?.payload.event).toBe("Spring camp");
  expect(screen.getByText("Event").nextElementSibling).toHaveTextContent("None");
});

test("the correction hides the event already recorded, and offers Last used only while a session runs (FR-OUT-41)", async () => {
  await store.setMeta({ session_event: "Cub camp", session_event_at: store.now() - SESSION_MS });
  const stove = await act.createItem(store, { name: "Stove" });
  await checkOutUnplanned(store, stove, "Scout camp");
  await checkOutUnplanned(store, tent, "Spring camp");
  renderInShell(<ItemPage store={store} id={tent} />);
  await user.click(screen.getByRole("button", { name: "Change event" }));
  const picker = () => screen.getByRole("region", { name: "Correct event" });
  await screen.findByRole("region", { name: "Correct event" });
  expect(picker()).not.toHaveTextContent("Last used");
  await user.type(within(picker()).getByLabelText("Event"), "camp");
  expect(within(picker()).queryByRole("button", { name: /Spring camp/ })).not.toBeInTheDocument();
  expect(within(picker()).getByRole("button", { name: /Scout camp/ })).toBeInTheDocument();
  await user.click(within(picker()).getByRole("button", { name: "Cancel" }));
  await screen.findByRole("button", { name: "Change event" });

  await inSession(store, "Cub camp");
  await user.click(await screen.findByRole("button", { name: "Change event" }));
  await screen.findByRole("region", { name: "Correct event" });
  expect(within(picker()).getByRole("button", { name: /Cub camp.*Last used/ })).toBeInTheDocument();
});

test("the correction offers Last used while the session waits for its event", async () => {
  await store.setMeta({ session_event: "Cub camp", session_event_at: store.now() - SESSION_MS });
  const stove = await act.createItem(store, { name: "Stove" });
  await mv.checkOut(store, stove, { waits: true });
  await checkOutUnplanned(store, tent, "Spring camp");
  renderInShell(<ItemPage store={store} id={tent} />);
  await user.click(screen.getByRole("button", { name: "Change event" }));
  const picker = await screen.findByRole("region", { name: "Correct event" });
  expect(within(picker).getByRole("button", { name: /Cub camp.*Last used/ })).toBeInTheDocument();
});

test("Back from changing the event returns to the item", async () => {
  await checkOutUnplanned(store, tent, "Spring camp");
  navigate("/items");
  navigate(`/items/${tent}`);
  renderInShell(<ItemPage store={store} id={tent} />);
  await user.click(screen.getByRole("button", { name: "Change event" }));
  expect(await screen.findByRole("region", { name: "Correct event" })).toBeInTheDocument();

  await user.click(screen.getByRole("button", { name: "Back" }));
  expect(await screen.findByRole("button", { name: "Change event" })).toBeInTheDocument();
  expect(location.pathname).toBe(`/items/${tent}`);
  expect(location.search).toBe("");

  await user.click(screen.getByRole("button", { name: "Back" }));
  await waitFor(() => expect(location.pathname).toBe("/items"));
});

test("a cold load of the event picker goes back to the item", async () => {
  await checkOutUnplanned(store, tent, "Spring camp");
  history.replaceState({ depth: 0 }, "", `/items/${tent}?change=1`);
  renderInShell(<ItemPage store={store} id={tent} />);
  expect(await screen.findByRole("region", { name: "Correct event" })).toBeInTheDocument();

  await user.click(screen.getByRole("button", { name: "Back" }));
  expect(await screen.findByRole("button", { name: "Change event" })).toBeInTheDocument();
  expect(location.pathname).toBe(`/items/${tent}`);
  expect(location.search).toBe("");
});

test("cancelling the event picker stays on the item", async () => {
  await checkOutUnplanned(store, tent, "Spring camp");
  renderInShell(<ItemPage store={store} id={tent} />);
  await user.click(screen.getByRole("button", { name: "Change event" }));
  await user.click(await screen.findByRole("button", { name: "Cancel" }));
  expect(await screen.findByRole("button", { name: "Change event" })).toBeInTheDocument();
  expect(location.pathname).toBe(`/items/${tent}`);
  expect(location.search).toBe("");
});

test("a pick after a cold load of the event picker lands on the item", async () => {
  await checkOutUnplanned(store, tent, "Spring camp");
  history.replaceState({ depth: 0 }, "", `/items/${tent}?change=1`);
  renderInShell(<ItemPage store={store} id={tent} />);
  await user.click(await screen.findByRole("button", { name: "No event" }));
  expect(await screen.findByRole("button", { name: "Change event" })).toBeInTheDocument();
  expect(location.pathname).toBe(`/items/${tent}`);
  expect(location.search).toBe("");
  expect(screen.getByText("Event").nextElementSibling).toHaveTextContent("None");
});

test("an event that cannot be saved shows the error and leaves the picker usable", async () => {
  const db = await openDb("closed", new IDBFactory());
  const broken = await Store.open(db, () => 1_756_684_800_000);
  await broken.setMeta({ token: "t", user: { id: "alice", name: "Alice", role: "admin", active: true } });
  const id = await act.createItem(broken, { name: "Stove" });
  await checkOutUnplanned(broken, id, "Spring camp");
  db.close();
  const logged = vi.spyOn(console, "error").mockImplementation(() => undefined);
  try {
    navigate(`/items/${id}?change=1`);
    renderInShell(<ItemPage store={broken} id={id} />);
    await user.click(await screen.findByRole("button", { name: "No event" }));
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "No event" })).toBeEnabled();
    expect(location.search).toBe("?change=1");
  } finally {
    logged.mockRestore();
  }
});

test("the event picker is ignored on an item that is in", async () => {
  navigate(`/items/${tent}?change=1`);
  renderInShell(<ItemPage store={store} id={tent} />);
  expect(await screen.findByRole("button", { name: "Edit" })).toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "Correct event" })).not.toBeInTheDocument();
  await waitFor(() => expect(location.search).toBe(""));
});

test("the event picker opens on an item linked to a reservation", async () => {
  await mv.checkOut(store, tent, { event: "Fall camp" });
  navigate(`/items/${tent}?change=1`);
  renderInShell(<ItemPage store={store} id={tent} />);
  expect(await screen.findByRole("region", { name: "Correct event" })).toBeInTheDocument();
});

test("an item returned while the event picker is open drops it, and a later check-out does not bring it back", async () => {
  await checkOutUnplanned(store, tent, "Spring camp");
  renderInShell(<ItemPage store={store} id={tent} />);
  await user.click(screen.getByRole("button", { name: "Change event" }));
  expect(await screen.findByRole("region", { name: "Correct event" })).toBeInTheDocument();

  await mv.checkIn(store, tent, {});
  expect(await screen.findByRole("button", { name: "Edit" })).toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "Correct event" })).not.toBeInTheDocument();
  await waitFor(() => expect(location.search).toBe(""));

  await checkOutUnplanned(store, tent, "Fall camp");
  expect(await screen.findByRole("button", { name: "Change event" })).toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "Correct event" })).not.toBeInTheDocument();
});

test("Change event asks first when a cleaner name is half typed", async () => {
  await mv.checkOut(store, tent);
  await mv.sendItemHome(store, tent, { cleaner: "Smith" });
  withDialog();
  await user.click(screen.getByRole("button", { name: "Change name" }));
  await user.type(screen.getByRole("textbox"), "x");
  await user.click(screen.getByRole("button", { name: "Change event" }));
  expect(await dialog()).toBeInTheDocument();
  expect(location.search).toBe("");
  expect(screen.queryByRole("region", { name: "Correct event" })).not.toBeInTheDocument();
});

test("while the event picker is open the move buttons are not shown", async () => {
  await checkOutUnplanned(store, tent, "Spring camp");
  renderInShell(<ItemPage store={store} id={tent} />);
  expect(screen.getByRole("button", { name: "Return" })).toBeInTheDocument();

  await user.click(screen.getByRole("button", { name: "Change event" }));
  expect(await screen.findByRole("region", { name: "Correct event" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Return" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Edit" })).not.toBeInTheDocument();
});

test("Change event asks first when a problem is half typed", async () => {
  await checkOutUnplanned(store, tent, "Spring camp");
  withDialog();
  await user.click(screen.getByRole("button", { name: "Report a problem" }));
  await user.type(screen.getByLabelText("Problem"), "pole bent");
  await user.click(screen.getByRole("button", { name: "Change event" }));
  expect(await dialog()).toBeInTheDocument();
  expect(location.search).toBe("");
  expect(screen.queryByRole("region", { name: "Correct event" })).not.toBeInTheDocument();
});

test("a move linked to a reservation links to it, and Change event relinks it to the corrected name (FR-OUT-41, FR-RES-38)", async () => {
  await mv.checkOut(store, tent, { event: "Fall cmap" });
  const typo = res.reservations(store.state)[0]!;
  renderInShell(<ItemPage store={store} id={tent} />);
  await user.click(screen.getByRole("link", { name: "Fall cmap" }));
  expect(location.pathname).toBe(`/events/${typo.id}`);

  navigate(`/items/${tent}`);
  await user.click(await screen.findByRole("button", { name: "Change event" }));
  const picker = await screen.findByRole("region", { name: "Correct event" });
  await user.type(within(picker).getByLabelText("Event"), "Fall camp");
  await user.click(within(picker).getByRole("button", { name: "Create" }));
  await waitFor(() => expect(res.reservation(store.state, typo.id)?.items).toEqual([]));
  const fixed = res.reservations(store.state).find((r) => r.event === "Fall camp")!;
  expect(item(store.state, tent)?.movement?.reservation_id).toBe(fixed.id);
  expect(fixed.items).toEqual([tent]);
  expect(res.reservation(store.state, typo.id)?.items).toEqual([]);
});

test("a description shows bold and bullets", async () => {
  const id = await act.createItem(store, { name: "Stove", description: "**Gas** only\n- hose\n- lighter" });
  navigate(`/items/${id}`);
  const { container } = renderInShell(<ItemPage store={store} id={id} />);
  expect(await screen.findByText("Gas", { selector: "strong" })).toBeInTheDocument();
  expect(container.querySelectorAll("dd.prose li")).toHaveLength(2);
});

test("a URL in a description is a link; no description shows a dash", async () => {
  const manual = await act.createItem(store, { name: "Stove", description: "Manual: https://a.b/stove." });
  navigate(`/items/${manual}`);
  const first = renderInShell(<ItemPage store={store} id={manual} />);
  expect(await screen.findByRole("link", { name: "https://a.b/stove" })).toHaveAttribute("href", "https://a.b/stove");
  first.unmount();

  navigate(`/items/${tent}`);
  const { container } = renderInShell(<ItemPage store={store} id={tent} />);
  await screen.findByText("Description");
  expect(container.querySelector("dd.prose")?.textContent).toBe("—");
});

test("a unit with no description shows its generic's, marked as from it (FR-INV-82)", async () => {
  const bags = await act.createGeneric(store, { name: "Bag of dodgeballs", description: "Six balls" });
  const unit = await act.createUnit(store, { parent_id: bags, number: "1" });
  navigate(`/items/${unit}`);
  const first = renderInShell(<ItemPage store={store} id={unit} />);
  expect(await screen.findByText("Six balls")).toBeInTheDocument();
  expect(screen.getByText("From Bag of dodgeballs")).toBeInTheDocument();
  first.unmount();

  await act.updateItem(store, unit, { description: "Two flat" });
  renderInShell(<ItemPage store={store} id={unit} />);
  expect(await screen.findByText("Two flat")).toBeInTheDocument();
  expect(screen.queryByText("Six balls")).toBeNull();
  expect(screen.queryByText("From Bag of dodgeballs")).toBeNull();
});

test("a unit's own purchase date is set on its Edit page, and empty falls back to the generic's (FR-INV-56)", async () => {
  const tents = await act.createGeneric(store, { name: "4-person tent", purchase_date: "2021-05-01" });
  const unit = await act.createUnit(store, { parent_id: tents, number: "1" });
  renderInShell(<ItemPage store={store} id={unit} />);
  await user.click(screen.getByText("Details"));
  expect(screen.getByText("2021-05-01 (from 4-person tent)")).toBeInTheDocument();

  await user.click(screen.getByRole("button", { name: "Edit" }));
  await user.type(screen.getByLabelText("Bought on"), "2023-06-02");
  await user.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(item(store.state, unit)?.purchase_date).toBe("2023-06-02"));
  await user.click(await screen.findByText("Details"));
  expect(screen.getByText("2023-06-02")).toBeInTheDocument();

  await user.click(screen.getByRole("button", { name: "Edit" }));
  await user.clear(screen.getByLabelText("Bought on"));
  await user.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(item(store.state, unit)?.purchase_date ?? null).toBeNull());
});

test("a unit edit records only what was changed, so a nickname set on another phone meanwhile stays", async () => {
  const tents = await act.createGeneric(store, { name: "4-person tent" });
  const unit = await act.createUnit(store, { parent_id: tents, number: "1" });
  renderInShell(<ItemPage store={store} id={unit} />);
  await user.click(screen.getByRole("button", { name: "Edit" }));
  await user.type(screen.getByLabelText("Bought on"), "2023-06-02");
  await store.receive([{ ...changedElsewhere("nickname", "Red", null), entity_id: unit }], 1);
  const before = store.pending.length;
  await user.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(item(store.state, unit)?.purchase_date).toBe("2023-06-02"));
  expect(store.pending.slice(before).map((e) => e.payload.field)).toEqual(["purchase_date"]);
  expect(item(store.state, unit)?.nickname).toBe("Red");
});
