import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test } from "vitest";
import * as act from "../lib/actions";
import { item } from "../lib/inventory";
import * as mv from "../lib/movement";
import * as res from "../lib/reservations";
import { navigate } from "../lib/router";
import type { Store } from "../lib/store";
import { unsaved } from "../lib/unsaved";
import { openStore, printCodes } from "./codeTestKit";
import { type FakeCamera, fakeCamera, stopFakeCamera } from "./scanTestKit";
import { alice, eventStrip, renderInShell, seedUsers } from "./moveTestKit";
import { Scan } from "./Scan";

// Scanning a pool's own code: it may carry one on its container (FR-TAG-15), and
// scanning it opens a count field straight away, instead of the one-tap card (FR-OUT-25).
let store: Store;
let bowls: string;

let camera: FakeCamera;

beforeEach(async () => {
  camera = fakeCamera();
  store = await openStore();
  await seedUsers(store, [alice]);
  await printCodes(store, ["AAAAAAAAAA"]);
  bowls = await act.createPool(store, { name: "Bowls" }, 20);
  await act.bindCode(store, "AAAAAAAAAA", bowls);
});

afterEach(() => {
  unsaved.cancel();
  stopFakeCamera();
});

const user = userEvent.setup();

const card = () => screen.getByRole("region", { name: "Bowls" });

test("scanning a pool's code offers Check out, Return, and Recount, like its own page (FR-OUT-25)", async () => {
  await mv.checkOutPool(store, bowls, { count: 4 });
  renderInShell(<Scan store={store} native />);
  await camera.scan("AAAAAAAAAA");
  await waitFor(() => expect(card()).toBeInTheDocument());
  expect(within(card()).getByRole("button", { name: "Check out" })).toBeInTheDocument();
  expect(within(card()).getByRole("button", { name: "Recount" })).toBeInTheDocument();

  await user.click(within(card()).getByRole("button", { name: "Return" }));
  expect(within(card()).getByLabelText("How many")).toHaveValue(4);
  await user.click(within(card()).getByRole("button", { name: "Return" }));
  await waitFor(() => expect(item(store.state, bowls)?.pool_out).toEqual({}));
});

test("a pool's first check-out of a session opens the count field at 1, moves, then asks the event (FR-OUT-05, FR-OUT-25)", async () => {
  renderInShell(<Scan store={store} native />);
  await camera.scan("AAAAAAAAAA");
  await waitFor(() => expect(card()).toBeInTheDocument());
  await user.click(within(card()).getByRole("button", { name: "Check out" }));
  expect(screen.queryByRole("region", { name: "Which event" })).not.toBeInTheDocument();
  const count = await within(card()).findByLabelText("How many");
  expect(count).toHaveValue(1);
  await user.clear(count);
  await user.type(count, "6");
  await user.click(within(card()).getByRole("button", { name: "Check out" }));
  await waitFor(() => expect(screen.queryByRole("region", { name: "Bowls" })).not.toBeInTheDocument());
  expect(item(store.state, bowls)?.pool_out).toEqual({ alice: 6 });
  expect(store.pending.filter((e) => e.type === "checked_out").map((e) => e.payload)).toEqual([
    { holder_id: "alice", count: 6, event: null, reservation_id: null },
  ]);

  const ask = await eventStrip();
  await user.type(within(ask).getByLabelText("Event"), "Cub camp");
  await user.click(within(ask).getByRole("button", { name: "Create" }));
  expect(await screen.findByText("Event: Cub camp")).toBeInTheDocument();
  const [cub] = res.reservations(store.state);
  expect(cub).toMatchObject({ event: "Cub camp", generics: [{ item_id: bowls, quantity: 6 }] });
  expect(screen.getByText("Event: Cub camp")).toBeInTheDocument();
});

test("a pool's confirmation opens the pool (FR-OUT-53)", async () => {
  renderInShell(<Scan store={store} native />);
  await camera.scan("AAAAAAAAAA");
  await waitFor(() => expect(card()).toBeInTheDocument());
  await user.click(within(card()).getByRole("button", { name: "Check out" }));
  await within(card()).findByLabelText("How many");
  await user.click(within(card()).getByRole("button", { name: "Check out" }));
  await user.click(within(await eventStrip()).getByRole("button", { name: "No event" }));
  await user.click(await screen.findByRole("link", { name: /^Checked out 1 · Bowls/ }));
  expect(location.pathname).toBe(`/items/${bowls}`);
});

test("scanning a pool's code takes the whole stack with All (FR-OUT-42)", async () => {
  renderInShell(<Scan store={store} native />);
  await camera.scan("AAAAAAAAAA");
  await waitFor(() => expect(card()).toBeInTheDocument());
  await user.click(within(card()).getByRole("button", { name: "Check out" }));
  await user.click(await within(card()).findByRole("button", { name: "All 20" }));
  await waitFor(() => expect(item(store.state, bowls)?.pool_out).toEqual({ alice: 20 }));
});

async function openPacking(generics: { item_id: string; quantity: number }[]) {
  const fall = await res.createReservation(store, {
    event: "Fall Camp",
    starts: "2026-10-02",
    ends: "2026-10-04",
    items: [],
    generics,
  });
  navigate(`/events/${fall}`);
  navigate(`/scan?reservation=${fall}`);
  renderInShell(<Scan store={store} native />);
  await camera.scan("AAAAAAAAAA");
  await waitFor(() => expect(card()).toBeInTheDocument());
  // A reservation's session has its event already (FR-RES-03): no question.
  await user.click(within(card()).getByRole("button", { name: "Check out" }));
  return fall;
}

async function packing(generics: { item_id: string; quantity: number }[]) {
  const fall = await openPacking(generics);
  const count = within(card()).getByLabelText("How many");
  await user.clear(count);
  await user.type(count, "6");
  await user.click(within(card()).getByRole("button", { name: "Check out" }));
  await waitFor(() => expect(screen.queryByRole("region", { name: "Bowls" })).not.toBeInTheDocument());
  return fall;
}

test("All while packing raises the camp's line to match (FR-OUT-42, FR-RES-07)", async () => {
  const fall = await openPacking([{ item_id: bowls, quantity: 4 }]);
  await user.click(within(card()).getByRole("button", { name: "All 20" }));
  await waitFor(() => expect(res.reservation(store.state, fall)?.generics).toEqual([{ item_id: bowls, quantity: 20 }]));
});

test("a count taken while packing a camp that overflows its line raises the line to match (FR-RES-07)", async () => {
  const fall = await packing([{ item_id: bowls, quantity: 4 }]);
  await waitFor(() => expect(res.reservation(store.state, fall)?.generics).toEqual([{ item_id: bowls, quantity: 6 }]));
  expect(item(store.state, bowls)?.pool_out).toEqual({ alice: 6 });
});

test("a pool taken while packing a camp that never listed it joins the list by count (FR-RES-07)", async () => {
  const fall = await packing([]);
  await waitFor(() => expect(res.reservation(store.state, fall)?.generics).toEqual([{ item_id: bowls, quantity: 6 }]));
});

test("the count panel is a keyboard form: a tap off the number box closes the pad, Return checks out once (FR-OUT-25)", async () => {
  renderInShell(<Scan store={store} native />);
  await camera.scan("AAAAAAAAAA");
  await waitFor(() => expect(card()).toBeInTheDocument());
  await user.click(within(card()).getByRole("button", { name: "Check out" }));
  const count = await within(card()).findByLabelText("How many");
  expect(count).toHaveFocus();
  expect(count.closest("form")).toBe(within(card()).getByRole("button", { name: "Check out" }).closest("form"));

  // A bare click, as on iOS: no focus moves for a tap on plain background.
  fireEvent.click(within(card()).getByRole("heading", { name: "Bowls" }));
  expect(count).not.toHaveFocus();

  count.focus();
  await user.clear(count);
  await user.type(count, "3{Enter}");
  await waitFor(() => expect(screen.queryByRole("region", { name: "Bowls" })).not.toBeInTheDocument());
  expect(item(store.state, bowls)?.pool_out).toEqual({ alice: 3 });
});

test("Return with an invalid count does nothing", async () => {
  renderInShell(<Scan store={store} native />);
  await camera.scan("AAAAAAAAAA");
  await waitFor(() => expect(card()).toBeInTheDocument());
  await user.click(within(card()).getByRole("button", { name: "Recount" }));
  const count = within(card()).getByLabelText("How many");
  await user.clear(count);
  await user.type(count, "{Enter}");
  expect(card()).toBeInTheDocument();
  expect(within(card()).getByLabelText("How many")).toHaveValue(null);
  expect(item(store.state, bowls)?.pool_in).toBe(20);
  expect(store.pending.some((e) => JSON.stringify(e).includes("recount"))).toBe(false);
});

test("Return in Taken home by does not send the stack home", async () => {
  await mv.checkOutPool(store, bowls, { count: 4 });
  renderInShell(<Scan store={store} native />);
  await camera.scan("AAAAAAAAAA");
  await waitFor(() => expect(card()).toBeInTheDocument());
  await user.click(within(card()).getByRole("button", { name: "Send home with…" }));
  await user.type(within(card()).getByLabelText("Taken home by"), "Dana{Enter}");
  expect(card()).toBeInTheDocument();
  expect(item(store.state, bowls)?.pool_out).toEqual({ alice: 4 });
  await user.click(within(card()).getByRole("button", { name: "Send home" }));
  await waitFor(() => expect(screen.queryByRole("region")).not.toBeInTheDocument());
});
