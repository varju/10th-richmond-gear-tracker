import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { IDBFactory } from "fake-indexeddb";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "./App";
import * as act from "./lib/actions";
import { createApi } from "./lib/api";
import { DAY_MS } from "./lib/clock";
import { openDb } from "./lib/db";
import { navigate } from "./lib/router";
import { awaitingAnswer, sessionEvent } from "./lib/session";
import { SNAPSHOT_VERSION, Store } from "./lib/store";

const T0 = 1_756_684_800_000;
let store: Store;
let calls: string[];
let down = false;

const fetchFake = async (input: string | URL | Request, init?: RequestInit): Promise<Response> => {
  if (down) throw new TypeError("Failed to fetch");
  const path = new URL(String(input), "http://x").pathname;
  calls.push(path);
  const json = (body: object, status = 200) => new Response(JSON.stringify({ ...body, server_time: T0 }), { status });
  if (path === "/auth/sign-in") {
    const body = JSON.parse(String(init?.body)) as { password: string };
    if (body.password !== "pw") return json({ error: "unauthorized", message: "wrong email or password" }, 401);
    return json({
      token: "tok",
      user: { id: "u1", name: "Alice", role: "admin", active: true },
    });
  }
  if (path === "/sync/bootstrap")
    return json({
      snapshot: { item: { a: { name: "Tent" }, b: { name: "Stove" } } },
      cursor: 2,
      log_id: "log-one",
    });
  if (path === "/sync/pull") return json({ events: [], cursor: 2, log_id: "log-one" });
  if (path === "/sync/push") return json({ accepted: [], rejected: [], log_id: "log-one" });
  if (path === "/me/deactivate") return json({});
  if (path === "/auth/redeem")
    return json({ token: "tok2", user: { id: "u2", name: "Bea", role: "user", active: true } });
  if (path === "/auth/sign-out") return json({});
  if (path.startsWith("/public/codes/"))
    return json({
      item: { name: "Tent" },
      group: { name: "10th Richmond", contact: "gear@example.org" },
    });
  return json({ error: "not_found", message: path }, 404);
};

afterEach(() => vi.unstubAllGlobals());

beforeEach(async () => {
  calls = [];
  down = false;
  navigate("/");
  store = await Store.open(await openDb("test", new IDBFactory()), () => T0);
});

const mount = () =>
  render(<App store={store} api={createApi({ fetch: fetchFake, token: () => store.meta.token })} now={() => T0} />);

test("signing in bootstraps and shows the inventory", async () => {
  mount();
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Email"), "alice@example.org");
  await user.type(screen.getByLabelText("Password"), "nope");
  await user.click(screen.getByRole("button", { name: "Sign in" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("wrong email or password");

  await user.clear(screen.getByLabelText("Password"));
  await user.type(screen.getByLabelText("Password"), "pw");
  await user.click(screen.getByRole("button", { name: "Sign in" }));

  // Home opens on what a locker needs; the gear it pulled down is a search away.
  expect(
    await screen.findByText(
      "Scan a code to check gear out, return it, or look it up. Search by name for gear with no sticker.",
    ),
  ).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Scan" })).toBeInTheDocument();
  await user.type(screen.getByLabelText("Search"), "tent");
  expect(screen.getByRole("link", { name: /Tent/ })).toBeInTheDocument();
  expect(calls).toEqual(["/auth/sign-in", "/auth/sign-in", "/sync/bootstrap"]);
  expect(store.meta.cursor).toBe(2);
});

test("unsent work shows in the banner and blocks signing out", async () => {
  await store.setMeta({
    token: "tok",
    user: { id: "u1", name: "Alice", role: "admin", active: true },
    cursor: 2,
    log_id: "log-one",
  });
  down = true;
  await store.record({
    entity_type: "item",
    entity_id: "a",
    type: "note_added",
    actor_id: "u1",
    payload: { text: "x" },
  });
  navigate("/");
  mount();
  const user = userEvent.setup();
  expect(await screen.findByRole("status")).toHaveTextContent("1 unsent record · offline");
  await user.click(screen.getByRole("button", { name: "Menu" }));
  expect(screen.getByRole("button", { name: "Sign out" })).toBeDisabled();
  expect(screen.getByText("Sign out after your unsent records are sent.")).toBeInTheDocument();
});

test("signing out keeps the waiting check-outs, and the next person signed in is not asked about them", async () => {
  await store.setMeta({
    token: "tok",
    user: { id: "u9", name: "Zed", role: "user", active: true },
    cursor: 2,
    log_id: "log-one",
    snapshot_version: SNAPSHOT_VERSION,
    session_event: "Cub camp",
    session_event_at: T0,
    session_waiting: ["m1"],
    session_waiting_user: "u9",
  });
  mount();
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Menu" }));
  await user.click(screen.getByRole("button", { name: "Sign out" }));
  await user.type(await screen.findByLabelText("Email"), "alice@example.org");
  await user.type(screen.getByLabelText("Password"), "pw");
  await user.click(screen.getByRole("button", { name: "Sign in" }));
  await screen.findByRole("link", { name: "Scan" });
  expect(store.meta).toMatchObject({ user: { id: "u1" }, session_waiting: ["m1"], session_waiting_user: "u9" });
  expect(awaitingAnswer(store.meta, T0)).toBe(false);
  expect(sessionEvent(store.meta, T0)).toEqual({ waits: true });
});

test("the banner opens the unsent records page", async () => {
  await store.setMeta({
    token: "tok",
    user: { id: "u1", name: "Alice", role: "admin", active: true },
    cursor: 2,
    log_id: "log-one",
  });
  down = true;
  await store.record({
    entity_type: "item",
    entity_id: "a",
    type: "note_added",
    actor_id: "u1",
    payload: { text: "x" },
  });
  navigate("/");
  mount();
  await userEvent.setup().click(await screen.findByRole("link", { name: /1 unsent record/ }));
  expect(location.pathname).toBe("/settings/unsent");
  expect(await screen.findByRole("heading", { name: "Unsent records" })).toBeInTheDocument();
});

test("offline, an unsent record opens its item", async () => {
  await store.setMeta({
    token: "tok",
    user: { id: "u1", name: "Alice", role: "admin", active: true },
    cursor: 2,
    log_id: "log-one",
  });
  down = true;
  const tent = await act.createItem(store, { name: "Tent 1" });
  navigate("/settings/unsent");
  mount();
  await userEvent.setup().click(await screen.findByRole("link", { name: /Created · Tent 1/ }));
  expect(location.pathname).toBe(`/items/${tent}`);
  expect(await screen.findByRole("heading", { name: "Tent 1" })).toBeInTheDocument();
});

test("a record made while online is pushed without anyone asking", async () => {
  await store.setMeta({
    token: "tok",
    user: { id: "u1", name: "Alice", role: "admin", active: true },
    cursor: 2,
    log_id: "log-one",
    snapshot_version: SNAPSHOT_VERSION,
  });
  mount();
  await waitFor(() => expect(calls).toContain("/sync/pull"));
  calls = [];

  await store.record({
    entity_type: "item",
    entity_id: "a",
    type: "note_added",
    actor_id: "u1",
    payload: { text: "x" },
  });
  await waitFor(() => expect(calls).toContain("/sync/push"));
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
});

test("records pending more than 3 days interrupt on open", async () => {
  // Record with a clock four days back, then open the app today.
  store = await Store.open(await openDb("test", new IDBFactory()), () => T0 - 4 * DAY_MS);
  await store.setMeta({
    token: "tok",
    user: { id: "u1", name: "Alice", role: "admin", active: true },
    cursor: 2,
    log_id: "log-one",
  });
  await store.record({
    entity_type: "item",
    entity_id: "a",
    type: "note_added",
    actor_id: "u1",
    payload: { text: "x" },
  });
  down = true;
  mount();
  expect(await screen.findByRole("alertdialog")).toHaveTextContent("1 record has been waiting 4 days ago");
  await userEvent.setup().click(screen.getByRole("button", { name: "Continue anyway" }));
  await waitFor(() => expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument());
});

test("a sticker scanned while signed out shows the public page, not the sign-in form (FR-PUB-01)", async () => {
  navigate("/g/AAAAAAAAAA");
  mount();

  expect(await screen.findByRole("heading", { name: "10th Richmond" })).toBeInTheDocument();
  expect(screen.queryByText("Tent")).not.toBeInTheDocument();
  expect(screen.queryByLabelText("Password")).not.toBeInTheDocument();
  expect(calls).toEqual(["/public/codes/AAAAAAAAAA"]);

  // A member who lands on one of our own stickers takes the way in.
  await userEvent.click(screen.getByRole("button", { name: "Sign in" }));
  expect(screen.getByLabelText("Password")).toBeInTheDocument();
});

const IPHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Version/17.0 Mobile Safari";
const APP = "https://apps.example.com/app/id1";

/** A phone that has synced a group with an iPhone app (NFR-DEP-12). */
async function iphoneWithApp() {
  vi.stubGlobal("navigator", { ...navigator, userAgent: IPHONE });
  await store.bootstrap(
    { item: { a: { name: "Tent" } }, setting: { group: { name: "10th Richmond", iphone_app_url: APP } } },
    2,
    "log-one",
  );
}

test("a member on an iPhone is pointed to the group's app at home (NFR-DEP-12)", async () => {
  await iphoneWithApp();
  await store.setMeta({ token: "tok", user: { id: "u1", name: "Alice", role: "admin", active: true } });
  mount();
  expect(await screen.findByRole("link", { name: "App Store" })).toHaveAttribute("href", APP);
});

test("a finder on an iPhone sees no install or app suggestion, here or at sign-in (NFR-DEP-13)", async () => {
  await iphoneWithApp();
  navigate("/g/AAAAAAAAAA");
  mount();
  expect(await screen.findByRole("heading", { name: "10th Richmond" })).toBeInTheDocument();
  const suggestion = () => screen.queryByText(/app for iPhone|Add to your home screen|App Store/);
  expect(suggestion()).not.toBeInTheDocument();

  await userEvent.click(screen.getByRole("button", { name: "Sign in" }));
  expect(screen.getByLabelText("Password")).toBeInTheDocument();
  expect(suggestion()).not.toBeInTheDocument();
});

test("any other path while signed out is the sign-in form", async () => {
  navigate("/items/a");
  mount();
  expect(await screen.findByLabelText("Password")).toBeInTheDocument();
});

test("deleting your account lands on the sign-in screen and says so (FR-USR-25)", async () => {
  await store.setMeta({
    token: "tok",
    user: { id: "u1", name: "Alice", role: "admin", active: true },
    cursor: 2,
    log_id: "log-one",
  });
  navigate("/settings/account");
  mount();
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Delete my account…" }));
  await user.click(screen.getByRole("button", { name: "Really delete? You cannot sign in again" }));

  expect(await screen.findByRole("status")).toHaveTextContent("Your account is deleted. An Admin can restore it.");
  expect(screen.getByLabelText("Password")).toBeInTheDocument();
  expect(calls).toContain("/me/deactivate");
  expect(calls).not.toContain("/auth/sign-out");
  expect(store.meta.token).toBeUndefined();
  expect(location.pathname).toBe("/");
});

async function deleteAccount() {
  await store.setMeta({
    token: "tok",
    user: { id: "u1", name: "Alice", role: "admin", active: true },
    cursor: 2,
    log_id: "log-one",
  });
  navigate("/settings/account");
  mount();
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Delete my account…" }));
  await user.click(screen.getByRole("button", { name: "Really delete? You cannot sign in again" }));
  expect(await screen.findByText("Your account is deleted. An Admin can restore it.")).toBeInTheDocument();
  return user;
}

test("the deleted-account message goes once someone signs in with a link and later signs out", async () => {
  const user = await deleteAccount();
  navigate("/join?token=GOOD");
  await user.type(await screen.findByLabelText("New password"), "battery staple");
  await user.type(screen.getByLabelText("Again"), "battery staple");
  await user.click(screen.getByRole("button", { name: "Set password and sign in" }));
  await user.click(await screen.findByRole("button", { name: "Menu" }));
  await user.click(screen.getByRole("button", { name: "Sign out" }));

  expect(await screen.findByLabelText("Password")).toBeInTheDocument();
  expect(screen.queryByText("Your account is deleted. An Admin can restore it.")).not.toBeInTheDocument();
});

test("the deleted-account message goes once someone signs in again", async () => {
  const user = await deleteAccount();
  await user.type(screen.getByLabelText("Email"), "bea@example.org");
  await user.type(screen.getByLabelText("Password"), "pw");
  await user.click(screen.getByRole("button", { name: "Sign in" }));
  await user.click(await screen.findByRole("button", { name: "Menu" }));
  await user.click(screen.getByRole("button", { name: "Sign out" }));

  expect(await screen.findByLabelText("Password")).toBeInTheDocument();
  expect(screen.queryByText("Your account is deleted. An Admin can restore it.")).not.toBeInTheDocument();
});

test.each([
  ["coming back to the front", () => document.dispatchEvent(new Event("visibilitychange"))],
  ["focusing the window", () => window.dispatchEvent(new Event("focus"))],
])("%s shows what another tab recorded", async (_, arrive) => {
  const db = await openDb("test", new IDBFactory());
  store = await Store.open(db, () => T0);
  mount();
  const other = await Store.open(db, () => T0);
  await other.record({
    entity_type: "item",
    entity_id: "a",
    type: "created",
    actor_id: "u1",
    payload: { name: "Tent" },
  });
  expect(store.items.a).toBeUndefined();

  arrive();

  await waitFor(() => expect(store.items.a).toMatchObject({ name: "Tent" }));
});
