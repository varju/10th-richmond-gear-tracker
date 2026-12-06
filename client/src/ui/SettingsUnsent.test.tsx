import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, test, vi } from "vitest";
import * as act from "../lib/actions";
import { raiseTicket } from "../lib/repairs";
import { navigate } from "../lib/router";
import type { Shell } from "../shell";
import type { Store } from "../lib/store";
import { localMinute } from "../lib/time";
import { openStore } from "./codeTestKit";
import { SettingsUnsent } from "./SettingsUnsent";

const T0 = 1_756_684_800_000;
let store: Store;

const shell: Shell = {
  busy: false,
  manualBusy: false,
  outcome: null,
  now: () => T0,
  sync: async () => undefined,
  syncNow: async () => undefined,
  signOut: async () => {},
};

beforeEach(async () => {
  store = await openStore();
  navigate("/settings/unsent", true);
});

const mount = (over: Partial<Shell> = {}) => render(<SettingsUnsent store={store} shell={{ ...shell, ...over }} />);

test("nothing pending says so", () => {
  mount();
  expect(screen.getByText("Nothing waiting. Everything on this device has been sent.")).toBeInTheDocument();
  expect(screen.queryByRole("list")).not.toBeInTheDocument();
});

test("pending records are listed oldest first, with what and when", async () => {
  await act.createItem(store, { name: "Tent 1" });
  await act.createItem(store, { name: "Stove" });
  mount();

  const rows = within(screen.getByRole("list", { name: "Unsent records" })).getAllByRole("listitem");
  expect(rows).toHaveLength(2);
  expect(rows[0]).toHaveTextContent("Tent 1");
  expect(rows[1]).toHaveTextContent("Stove");
  const [first, second] = store.pending;
  expect(rows[0]).toHaveTextContent(localMinute(first!.occurred_at));
  expect(rows[1]).toHaveTextContent(localMinute(second!.occurred_at));
});

test("a failed sync shows its message once", async () => {
  await act.createItem(store, { name: "Tent 1" });
  mount({ outcome: { ok: false, reason: "error", message: "server said 500" } });
  expect(screen.getAllByText(/server said 500/)).toHaveLength(1);
});

test("a code's bind and release both name the item", async () => {
  const tent = await act.createItem(store, { name: "Tent 1" });
  await act.bindCode(store, "CODE1", tent);
  await act.releaseCode(store, "CODE1");
  mount();
  const rows = within(screen.getByRole("list", { name: "Unsent records" })).getAllByRole("listitem");
  const code = rows.filter((r) => /Code (assigned|freed)/.test(r.textContent ?? ""));
  expect(code).toHaveLength(2);
  for (const r of code) expect(r).toHaveTextContent("Tent 1");
});

test("Send now asks for a sync, and waits while one the person started runs", async () => {
  const syncNow = vi.fn(async () => undefined);
  const view = mount({ syncNow });
  await userEvent.setup().click(screen.getByRole("button", { name: "Send now" }));
  expect(syncNow).toHaveBeenCalledTimes(1);

  view.unmount();
  mount({ syncNow, manualBusy: true });
  expect(screen.getByRole("button", { name: "Send now" })).toBeDisabled();
});

test("unsent records are listed with no Delete button", async () => {
  await act.createItem(store, { name: "Tent 1" });
  mount();
  expect(within(screen.getByRole("list", { name: "Unsent records" })).getAllByRole("listitem")).toHaveLength(1);
  expect(screen.queryByRole("button", { name: /Delete/ })).not.toBeInTheDocument();
});

const unsentRows = () => within(screen.getByRole("list", { name: "Unsent records" })).getAllByRole("listitem");

test("a record about an item opens that item", async () => {
  const tent = await act.createItem(store, { name: "Tent 1" });
  mount();
  await userEvent.setup().click(within(unsentRows()[0]!).getByRole("link"));
  expect(location.pathname).toBe(`/items/${tent}`);
});

test("a ticket and a code open the item they are about", async () => {
  const tent = await act.createItem(store, { name: "Tent 1" });
  await raiseTicket(store, tent, "zipper broken");
  await act.bindCode(store, "CODE1", tent);
  mount();
  const user = userEvent.setup();
  for (const i of [1, 2]) {
    navigate("/settings/unsent", true);
    await user.click(within(unsentRows()[i]!).getByRole("link"));
    expect(location.pathname).toBe(`/items/${tent}`);
  }
});

test("a record with no item stays plain text", async () => {
  await act.createLocation(store, "Hall cupboard");
  mount();
  const rows = unsentRows();
  expect(rows).toHaveLength(1);
  expect(rows[0]).toHaveTextContent("Hall cupboard");
  expect(within(rows[0]!).queryByRole("link")).toBeNull();
});

test("a merged item's records open the item it was merged into", async () => {
  const a = await act.createItem(store, { name: "Tent 1" });
  const b = await act.createItem(store, { name: "Tent 2" });
  await act.mergeItem(store, a, b);
  mount();
  const user = userEvent.setup();
  expect(unsentRows()[0]).toHaveTextContent("Tent 1");
  for (const i of [0, 2]) {
    navigate("/settings/unsent", true);
    await user.click(within(unsentRows()[i]!).getByRole("link"));
    expect(location.pathname).toBe(`/items/${b}`);
  }
});

test("a deleted item's records still open its page", async () => {
  const tent = await act.createItem(store, { name: "Tent 1" });
  await act.deleteItem(store, tent);
  mount();
  const rows = unsentRows();
  for (const r of rows) expect(within(r).getByRole("link")).toBeInTheDocument();
  await userEvent.setup().click(within(rows[0]!).getByRole("link"));
  expect(location.pathname).toBe(`/items/${tent}`);
});
