import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, test, vi } from "vitest";
import * as act from "../lib/actions";
import { startAppVersion } from "../lib/appVersion";
import { BASE, navigate } from "../lib/router";
import type { Shell } from "../shell";
import type { Store } from "../lib/store";
import { openStore } from "./codeTestKit";
import { Settings } from "./Settings";

// Settings is a list: who is signed in, the sync line, and a link to each
// section. Sign out lives in the menu, not here.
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
  navigate("/settings", true);
});

const mount = (over: Partial<typeof shell> = {}) => render(<Settings store={store} shell={{ ...shell, ...over }} />);

test("an Admin sees every section, in order", () => {
  mount();
  const links = within(screen.getByRole("navigation", { name: "Settings" })).getAllByRole("link");
  expect(links.map((b) => b.textContent)).toEqual([
    "General",
    "Mail",
    "Calendars",
    "Backups",
    "Locations",
    "Categories",
    "Print QR codes",
    "Export and import",
    "Audit log",
    "Your devices",
    "Notifications",
    "AI assistant",
    "Delete my account",
  ]);
});

test("the unsent link shows only while something is pending", async () => {
  mount();
  expect(screen.queryByRole("link", { name: /unsent record/ })).not.toBeInTheDocument();
  cleanup();

  await act.createItem(store, { name: "Tent 1" });
  mount();
  await userEvent.setup().click(screen.getByRole("link", { name: "1 unsent record" }));
  expect(location.pathname).toBe("/settings/unsent");
});

test("a link opens its own page", async () => {
  mount();
  await userEvent.setup().click(screen.getByRole("link", { name: "General" }));
  expect(location.pathname).toBe("/settings/group");
});

test("a User has no admin sections, only their own", async () => {
  await store.setMeta({ user: { id: "bea", name: "Bea", role: "user", active: true } });
  mount();
  const links = within(screen.getByRole("navigation", { name: "Settings" })).getAllByRole("link");
  expect(links.map((b) => b.textContent)).toEqual([
    "Your devices",
    "Notifications",
    "AI assistant",
    "Delete my account",
  ]);
});

test("a refused record shows a count above Your devices, and opens the list", async () => {
  const event = await store.record({
    entity_type: "item",
    entity_id: "tent-1",
    type: "note_added",
    actor_id: "alice",
    payload: { text: "hi" },
  });
  await store.pushed([], [{ id: event.id, reason: "not today" }]);
  mount();

  const links = within(screen.getByRole("navigation", { name: "Settings" })).getAllByRole("link");
  const names = links.map((b) => b.textContent);
  expect(names).toContain("1 record the server refused");
  expect(names.indexOf("1 record the server refused")).toBeLessThan(names.indexOf("Your devices"));

  await userEvent.setup().click(screen.getByRole("link", { name: "1 record the server refused" }));
  expect(location.pathname).toBe("/settings/refused");
});

// The background poll sets `busy` too (client/src/lib/autosync.ts), but the button
// must only disable for a sync it started itself, or it flickers every 30s.
test("the background poll running does not disable Sync now", () => {
  mount({ busy: true, manualBusy: false });
  expect(screen.getByRole("button", { name: "Sync now" })).not.toBeDisabled();
});

test("a sync the button started disables it until it finishes", () => {
  mount({ manualBusy: true });
  expect(screen.getByRole("button", { name: "Sync now" })).toBeDisabled();
});

test("Sync now calls the shell's syncNow, not its plain sync", async () => {
  const syncNow = vi.fn(async () => undefined);
  const plainSync = vi.fn(async () => undefined);
  mount({ sync: plainSync, syncNow });
  await userEvent.setup().click(screen.getByRole("button", { name: "Sync now" }));
  expect(syncNow).toHaveBeenCalledOnce();
  expect(plainSync).not.toHaveBeenCalled();
});

// __GIT_SHA__ is a compile-time constant, baked in by vite.config.ts from the
// GIT_SHA environment variable. Under vitest that variable is unset, so this
// is always "dev" here; the linked-commit rendering is covered by
// `GIT_SHA=... npm run build` in the Makefile task's verification instead.
test("with no build sha, the foot says Source: dev and links nowhere", () => {
  mount();
  const foot = screen.getByText(/^Source:/).closest("p") as HTMLElement;
  expect(foot).toHaveTextContent("Source: dev");
  expect(within(foot).queryAllByRole("link")).toHaveLength(0);
});

test("a role dropped on the server takes the admin sections away on the next sync", async () => {
  await store.receive(
    [
      {
        id: "010000000000000000000000A1",
        entity_type: "user",
        entity_id: "alice",
        type: "field_changed",
        actor_id: "bea",
        device_id: "server",
        device_seq: 1,
        occurred_at: T0,
        clock_offset: 0,
        effective_at: T0,
        received_at: T0,
        payload: { field: "role", value: "user", old: "admin" },
        seq: 1,
      },
    ],
    1,
  );
  mount();
  const links = within(screen.getByRole("navigation", { name: "Settings" })).getAllByRole("link");
  expect(links.map((b) => b.textContent)).toEqual([
    "Your devices",
    "Notifications",
    "AI assistant",
    "Delete my account",
  ]);
});

test("the foot links to the privacy policy (FR-PUB-07)", () => {
  mount();
  const link = screen.getByRole("link", { name: "Privacy" });
  expect(link).toHaveAttribute("href", `${location.origin}${BASE}/privacy`);
  expect(link).toHaveAttribute("target", "_blank");
});

test("the app shows its version and build (NFR-DEP-15)", async () => {
  await startAppVersion({ nativePromise: async () => ({ version: "1.0.4", build: "57" }) }, true);
  mount();
  expect(screen.getByText("App 1.0.4 (57)")).toBeInTheDocument();
});

test("the web build shows no app version", async () => {
  await startAppVersion(undefined, false);
  mount();
  expect(screen.queryByText(/^App /)).not.toBeInTheDocument();
});

test("a refused photo counts with the refused records", async () => {
  const tent = await act.createItem(store, { name: "Tent 1" });
  await store.queuePhoto({
    id: "01000000000000000000000AAA",
    entity_type: "item",
    entity_id: tent,
    bytes: new ArrayBuffer(3),
    content_type: "image/jpeg",
    created_at: T0,
    refused: "a photo may be at most 5 MB",
  });
  mount();
  expect(await screen.findByRole("link", { name: "1 record the server refused" })).toBeInTheDocument();
});
