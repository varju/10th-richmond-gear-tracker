import { fireEvent, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import * as act from "../lib/actions";
import { createApi, type ServerEvent } from "../lib/api";
import { pendingPhotos } from "../lib/photos";
import type { Store } from "../lib/store";
import { openStore } from "./codeTestKit";
import { renderInShell } from "./moveTestKit";
import { Photos, useBlockFileDrop } from "./Photos";

// Photos on an item: fetched when online, counted when not, queued when taken (FR-INV-11).
const T0 = 1_756_684_800_000;
let store: Store;
let tent: string;
const user = userEvent.setup();

beforeEach(async () => {
  store = await openStore();
  tent = await act.createItem(store, { name: "Tent 1" });
  vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: (b: Blob) => `blob:${b.size}` }));
});

afterEach(() => vi.unstubAllGlobals());

const on = () => ({ entity_type: "item", entity_id: tent });

async function serverHas(...ids: string[]) {
  const events = ids.map(
    (photo_id, i): ServerEvent => ({
      id: `0100000000000000000000${String(i + 1).padStart(4, "0")}`,
      entity_type: "item",
      entity_id: tent,
      type: "photo_added",
      actor_id: "alice",
      device_id: "server",
      device_seq: i + 1,
      occurred_at: T0,
      clock_offset: 0,
      effective_at: T0 + i,
      received_at: T0,
      seq: i + 1,
      payload: { photo_id, content_type: "image/jpeg", size: 10 + i },
    }),
  );
  await store.receive(events, ids.length);
}

const online = createApi({
  fetch: async (input) => new Response(new Blob([String(input)], { type: "image/jpeg" }), { status: 200 }),
  token: () => "t",
});
const offline = createApi({
  fetch: async () => {
    throw new TypeError("Failed to fetch");
  },
  token: () => "t",
});

test("with a connection the photos are fetched and shown; one can be removed", async () => {
  await serverHas("01000000000000000000000AAA", "01000000000000000000000BBB");
  renderInShell(<Photos store={store} on={on()} />, Date.now, online);
  const thumbs = await screen.findAllByRole("button", { name: "View photo" });
  expect(thumbs).toHaveLength(2);

  await user.click(thumbs[0]!);
  expect(screen.getByRole("dialog", { name: "Photo" })).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Remove" }));
  await user.click(screen.getByRole("button", { name: "Really remove?" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  expect(store.pending.at(-1)).toMatchObject({
    type: "photo_removed",
    payload: { photo_id: "01000000000000000000000AAA" },
  });
  expect(screen.getAllByRole("button", { name: "View photo" })).toHaveLength(1);
});

test("one photo the server fails on does not hide the others", async () => {
  await serverHas("01000000000000000000000EEE", "01000000000000000000000FFF", "01000000000000000000000GGG");
  const flaky = createApi({
    fetch: async (input) =>
      String(input).includes("FFF")
        ? new Response("{}", { status: 500 })
        : new Response(new Blob([String(input)], { type: "image/jpeg" }), { status: 200 }),
    token: () => "t",
  });
  renderInShell(<Photos store={store} on={on()} />, Date.now, flaky);
  expect(await screen.findAllByRole("button", { name: "View photo" })).toHaveLength(2);
  expect(screen.getByText("1 photo · could not load")).toBeInTheDocument();
  expect(screen.queryByText(/loading/)).not.toBeInTheDocument();
});

test("a photo the server no longer has reads could not load, not loading", async () => {
  await serverHas("01000000000000000000000HHH", "01000000000000000000000JJJ");
  const gone = createApi({
    fetch: async (input) =>
      String(input).includes("HHH")
        ? new Response("{}", { status: 404 })
        : new Response(new Blob([String(input)], { type: "image/jpeg" }), { status: 200 }),
    token: () => "t",
  });
  renderInShell(<Photos store={store} on={on()} />, Date.now, gone);
  expect(await screen.findByText("1 photo · could not load")).toBeInTheDocument();
  expect(screen.getAllByRole("button", { name: "View photo" })).toHaveLength(1);
});

test("a refused session shows the reason and stops fetching", async () => {
  await serverHas("01000000000000000000000KKK", "01000000000000000000000LLL");
  const calls: string[] = [];
  const denied = createApi({
    fetch: async (input) => {
      calls.push(String(input));
      return new Response(JSON.stringify({ error: "deactivated", message: "Account deactivated" }), {
        status: 401,
        headers: { "content-type": "application/json" },
      });
    },
    token: () => "t",
  });
  renderInShell(<Photos store={store} on={on()} />, Date.now, denied);
  expect(await screen.findByRole("alert")).toHaveTextContent("Account deactivated");
  expect(calls).toHaveLength(1);
});

test("going offline part way keeps the photos already fetched", async () => {
  await serverHas("01000000000000000000000MMM", "01000000000000000000000NNN");
  const dropping = createApi({
    fetch: async (input) => {
      if (String(input).includes("NNN")) throw new TypeError("Failed to fetch");
      return new Response(new Blob([String(input)], { type: "image/jpeg" }), { status: 200 });
    },
    token: () => "t",
  });
  renderInShell(<Photos store={store} on={on()} />, Date.now, dropping);
  expect(await screen.findByText("1 photo · need a connection to view")).toBeInTheDocument();
  expect(screen.getAllByRole("button", { name: "View photo" })).toHaveLength(1);
});

test("offline, the count is all there is", async () => {
  // Ids this session has not fetched: the strip caches what it has seen.
  await serverHas("01000000000000000000000CCC", "01000000000000000000000DDD");
  renderInShell(<Photos store={store} on={on()} />, Date.now, offline);
  expect(await screen.findByText("2 photos · need a connection to view")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "View photo" })).not.toBeInTheDocument();
});

test("a new photo waits on the device and asks for a sync", async () => {
  const { sync } = renderInShell(<Photos store={store} on={on()} />, Date.now, offline);
  const input = screen.getByLabelText("Photo file") as HTMLInputElement;
  const file = new File(["not really a jpeg"], "tent.jpg", { type: "image/jpeg" });
  fireEvent.change(input, { target: { files: [file] } });

  expect(await screen.findByText("1 photo waiting to upload")).toBeInTheDocument();
  expect((await pendingPhotos(store, on())).length).toBe(1);
  expect(sync).toHaveBeenCalled();
});

function drag(type: string, types: string[], files: File[] = [], target: Node = document) {
  return fireEvent(
    target,
    Object.assign(new Event(type, { bubbles: true, cancelable: true }), { dataTransfer: { types, files } }),
  );
}
const jpeg = () => new File(["not really a jpeg"], "tent.jpg", { type: "image/jpeg" });

test("an image file dropped on the page waits on the device and asks for a sync", async () => {
  const { sync } = renderInShell(<Photos store={store} on={on()} />, Date.now, offline);
  drag("dragenter", ["Files"]);
  expect(screen.getByText("Drop to add a photo")).toBeInTheDocument();
  drag("drop", ["Files"], [jpeg()]);

  expect(await screen.findByText("1 photo waiting to upload")).toBeInTheDocument();
  expect(screen.queryByText("Drop to add a photo")).not.toBeInTheDocument();
  expect(sync).toHaveBeenCalled();
});

test("the drop target goes away when the drag leaves", () => {
  renderInShell(<Photos store={store} on={on()} />, Date.now, offline);
  drag("dragenter", ["Files"]);
  drag("dragleave", ["Files"]);
  expect(screen.queryByText("Drop to add a photo")).not.toBeInTheDocument();
});

test("a dropped file that is not an image is refused", async () => {
  renderInShell(<Photos store={store} on={on()} />, Date.now, offline);
  drag("drop", ["Files"], [new File(["x"], "list.pdf", { type: "application/pdf" })]);
  expect(await screen.findByText("Only photos can be dropped here")).toBeInTheDocument();
  expect(await pendingPhotos(store, on())).toHaveLength(0);
});

test("a photo the app cannot keep does not stop the others", async () => {
  const { sync } = renderInShell(<Photos store={store} on={on()} />, Date.now, offline);
  drag("drop", ["Files"], [new File(["x"], "a.gif", { type: "image/gif" }), jpeg()]);
  expect(await screen.findByText("1 photo waiting to upload")).toBeInTheDocument();
  expect(screen.getByRole("alert")).toBeInTheDocument();
  expect(sync).toHaveBeenCalled();
});

test("a drop that mixes in a non-image keeps the photos and says what was skipped", async () => {
  renderInShell(<Photos store={store} on={on()} />, Date.now, offline);
  drag("drop", ["Files"], [jpeg(), new File(["x"], "list.pdf", { type: "application/pdf" })]);
  expect(await screen.findByText("1 file skipped: not a photo")).toBeInTheDocument();
  await waitFor(async () => expect(await pendingPhotos(store, on())).toHaveLength(1));
});

test("a drop while a photo is open adds nothing", async () => {
  await serverHas("01000000000000000000000AAA");
  renderInShell(<Photos store={store} on={on()} />, Date.now, online);
  await user.click(await screen.findByRole("button", { name: "View photo" }));
  drag("dragenter", ["Files"]);
  expect(screen.queryByText("Drop to add a photo")).not.toBeInTheDocument();
  drag("drop", ["Files"], [jpeg()]);
  expect(await pendingPhotos(store, on())).toHaveLength(0);
});

test("a file dropped where there are no photos is not opened by the browser", () => {
  function Form() {
    useBlockFileDrop(true);
    return null;
  }
  renderInShell(<Form />, Date.now, offline);
  const e = Object.assign(new Event("drop", { bubbles: true, cancelable: true }), {
    dataTransfer: { types: ["Files"], files: [] },
  });
  document.dispatchEvent(e);
  expect(e.defaultPrevented).toBe(true);
});

test("a file dropped on a text box is not a photo, and the browser does not open it", async () => {
  renderInShell(
    <>
      <input aria-label="Note" />
      <Photos store={store} on={on()} />
    </>,
    Date.now,
    offline,
  );
  const note = screen.getByLabelText("Note");
  drag("dragenter", ["Files"], [], note);
  expect(screen.queryByText("Drop to add a photo")).not.toBeInTheDocument();
  expect(drag("drop", ["Files"], [jpeg()], note)).toBe(false);
  expect(await pendingPhotos(store, on())).toHaveLength(0);
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

test("the drop target hides over a text box and comes back past it", () => {
  renderInShell(
    <>
      <input aria-label="Note" />
      <Photos store={store} on={on()} />
    </>,
    Date.now,
    offline,
  );
  const note = screen.getByLabelText("Note");
  drag("dragenter", ["Files"], [], document.body);
  expect(screen.getByText("Drop to add a photo")).toBeInTheDocument();
  drag("dragenter", ["Files"], [], note);
  drag("dragleave", ["Files"], [], document.body);
  expect(screen.queryByText("Drop to add a photo")).not.toBeInTheDocument();
  drag("dragenter", ["Files"], [], document.body);
  drag("dragleave", ["Files"], [], note);
  expect(screen.getByText("Drop to add a photo")).toBeInTheDocument();
});

test("a file dropped while another dialog is up adds nothing", async () => {
  renderInShell(
    <>
      <div role="alertdialog" aria-label="Unsaved changes" />
      <Photos store={store} on={on()} />
    </>,
    Date.now,
    offline,
  );
  drag("dragenter", ["Files"]);
  expect(screen.queryByText("Drop to add a photo")).not.toBeInTheDocument();
  drag("drop", ["Files"], [jpeg()]);
  expect(await pendingPhotos(store, on())).toHaveLength(0);
});

test("a file dropped on the open menu adds nothing, and the browser does not open it", async () => {
  renderInShell(
    <main className="behind-menu">
      <Photos store={store} on={on()} />
    </main>,
    Date.now,
    offline,
  );
  drag("dragenter", ["Files"]);
  expect(screen.queryByText("Drop to add a photo")).not.toBeInTheDocument();
  expect(drag("drop", ["Files"], [jpeg()])).toBe(false);
  expect(await pendingPhotos(store, on())).toHaveLength(0);
});

test("dragging text shows no drop target", () => {
  renderInShell(<Photos store={store} on={on()} />, Date.now, offline);
  drag("dragenter", ["text/plain"]);
  expect(screen.queryByText("Drop to add a photo")).not.toBeInTheDocument();
});
