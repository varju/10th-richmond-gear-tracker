import { IDBFactory } from "fake-indexeddb";
import { beforeEach, expect, test, vi } from "vitest";
import * as act from "./actions";
import { createApi, type ServerEvent } from "./api";
import { openDb } from "./db";
import { pendingPhotos, photosOf, queuePhoto, refusedPhotos, removePhoto, uploadPhotos } from "./photos";
import { Store } from "./store";

const T0 = 1_756_684_800_000;
const PHOTO = "01000000000000000000000AAA";

let store: Store;
let tent: string;
let clock: number;

beforeEach(async () => {
  clock = T0;
  store = await Store.open(await openDb("photos", new IDBFactory()), () => clock++);
  await store.setMeta({ token: "t", user: { id: "alice", name: "Alice", role: "user", active: true } });
  tent = await act.createItem(store, { name: "Tent 1" });
  await store.pushed(
    store.pending.map((e) => e.id),
    [],
  );
});

const on = () => ({ entity_type: "item", entity_id: tent });
const jpeg = (text = "not really a jpeg") => new Blob([text], { type: "image/jpeg" });

/** The server's answer to photo uploads, and a record of what it was sent. */
function fakeServer(status: number | number[] = 200) {
  const puts: { url: string; type: string | null; bytes: number }[] = [];
  let down = false;
  const fetch = async (input: string | URL | Request, init?: RequestInit): Promise<Response> => {
    if (down) throw new TypeError("Failed to fetch");
    const url = new URL(String(input), "http://x");
    const headers = new Headers(init?.headers);
    const body = init?.body as Blob;
    puts.push({ url: url.pathname + url.search, type: headers.get("Content-Type"), bytes: body.size });
    const code = Array.isArray(status) ? status[puts.length - 1] ?? 200 : status;
    return new Response(JSON.stringify({ error: "bad_request", message: "no", server_time: T0 }), { status: code });
  };
  return { puts, fetch, goDown: () => (down = true) };
}

test("a photo waits on the device with the entity it is for (FR-INV-11)", async () => {
  const id = await queuePhoto(store, on(), jpeg());
  const [waiting] = await pendingPhotos(store, on());
  expect(waiting).toMatchObject({ id, entity_type: "item", entity_id: tent, content_type: "image/jpeg" });
  expect(waiting!.bytes.byteLength).toBe(jpeg().size);
  expect(await pendingPhotos(store, { entity_type: "item", entity_id: "other" })).toEqual([]);
});

test("a photo needs an entity, a signed-in user, and an image type", async () => {
  await expect(queuePhoto(store, { entity_type: "item", entity_id: "nope" }, jpeg())).rejects.toThrow("no such item");
  await expect(queuePhoto(store, on(), new Blob(["x"], { type: "text/plain" }))).rejects.toThrow(/not a photo/);
  await store.setMeta({ user: undefined });
  await expect(queuePhoto(store, on(), jpeg())).rejects.toThrow("not signed in");
});

test("uploads go up oldest first as raw bytes, and leave the queue once the server has them", async () => {
  const server = fakeServer();
  const a = await queuePhoto(store, on(), jpeg("first"));
  const b = await queuePhoto(store, on(), jpeg("second, longer"));
  const api = createApi({ fetch: server.fetch, token: () => "t" });

  expect(await uploadPhotos(store, api)).toBe(2);
  expect(server.puts.map((p) => p.url)).toEqual([
    `/photos/${a}?entity_type=item&entity_id=${tent}`,
    `/photos/${b}?entity_type=item&entity_id=${tent}`,
  ]);
  expect(server.puts.map((p) => [p.type, p.bytes])).toEqual([
    ["image/jpeg", 5],
    ["image/jpeg", 14],
  ]);
  expect(await pendingPhotos(store)).toEqual([]);
});

test("offline stops the uploads and keeps every photo", async () => {
  const server = fakeServer();
  server.goDown();
  await queuePhoto(store, on(), jpeg());
  await queuePhoto(store, on(), jpeg());
  expect(await uploadPhotos(store, createApi({ fetch: server.fetch, token: () => "t" }))).toBe(0);
  expect((await pendingPhotos(store)).length).toBe(2);
});

test("a refused photo stays on the device with the server's reason, and no longer counts as waiting", async () => {
  const server = fakeServer(400);
  const id = await queuePhoto(store, on(), jpeg());
  expect(await refusedPhotos(store)).toEqual([]);
  expect(await uploadPhotos(store, createApi({ fetch: server.fetch, token: () => "t" }))).toBe(0);
  expect(await pendingPhotos(store)).toEqual([]);
  const refused = await refusedPhotos(store);
  expect(refused).toHaveLength(1);
  expect(refused[0]).toMatchObject({ id, refused: "no" });
  expect(refused[0]!.bytes.byteLength).toBe(jpeg().size);
});

test("a refused photo is not sent again", async () => {
  const server = fakeServer(400);
  const api = createApi({ fetch: server.fetch, token: () => "t" });
  await queuePhoto(store, on(), jpeg());
  await uploadPhotos(store, api);
  await uploadPhotos(store, api);
  expect(server.puts).toHaveLength(1);
  expect(await refusedPhotos(store)).toHaveLength(1);
});

test("a refusal does not hold up the photos behind it", async () => {
  const server = fakeServer([404, 200]);
  const a = await queuePhoto(store, on(), jpeg("first"));
  await queuePhoto(store, on(), jpeg("second"));
  expect(await uploadPhotos(store, createApi({ fetch: server.fetch, token: () => "t" }))).toBe(1);
  expect(await pendingPhotos(store)).toEqual([]);
  expect((await refusedPhotos(store)).map((p) => p.id)).toEqual([a]);
  expect(server.puts).toHaveLength(2);
});

test("a retryable refusal (503) stops uploads and keeps the photo, unlike Offline it is still reported", async () => {
  const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
  const server = fakeServer(503);
  await queuePhoto(store, on(), jpeg());
  expect(await uploadPhotos(store, createApi({ fetch: server.fetch, token: () => "t" }))).toBe(0);
  expect((await pendingPhotos(store)).length).toBe(1);
  expect(warn).toHaveBeenCalledWith(expect.stringMatching(/will retry/));
  warn.mockRestore();
});

test("a 413 (too large) is kept as refused like any other refusal a retry cannot fix", async () => {
  const server = fakeServer(413);
  await queuePhoto(store, on(), jpeg());
  expect(await uploadPhotos(store, createApi({ fetch: server.fetch, token: () => "t" }))).toBe(0);
  expect(await refusedPhotos(store)).toMatchObject([{ refused: "no" }]);
});

test("a photo whose entity the server may not have yet is held back, not refused", async () => {
  const server = fakeServer(404);
  const fresh = await act.createItem(store, { name: "Tent 2" });
  await queuePhoto(store, { entity_type: "item", entity_id: fresh }, jpeg());
  const api = createApi({ fetch: server.fetch, token: () => "t" });
  expect(await uploadPhotos(store, api)).toBe(0);
  expect(server.puts).toHaveLength(0);
  expect(await refusedPhotos(store)).toEqual([]);
  expect(await pendingPhotos(store)).toHaveLength(1);
});

test("a photo is held back only for an unsent create: a refused create does not strand it", async () => {
  const server = fakeServer(404);
  const fresh = await act.createItem(store, { name: "Tent 2" });
  await queuePhoto(store, { entity_type: "item", entity_id: fresh }, jpeg());
  await store.pushed([], [{ id: store.pending[0]!.id, reason: "no" }]);
  expect(await uploadPhotos(store, createApi({ fetch: server.fetch, token: () => "t" }))).toBe(0);
  expect(server.puts).toHaveLength(1);
  expect(await refusedPhotos(store)).toMatchObject([{ refused: "no" }]);
});

test("a photo discarded during its upload is not brought back by the refusal", async () => {
  const id = await queuePhoto(store, on(), jpeg());
  const fetch = async () => {
    await store.dropQueuedPhoto(id);
    return new Response(JSON.stringify({ error: "bad_request", message: "no" }), { status: 400 });
  };
  await uploadPhotos(store, createApi({ fetch, token: () => "t" }));
  expect(await refusedPhotos(store)).toEqual([]);
  expect(await pendingPhotos(store)).toEqual([]);
});

test("a JSON refusal with no message and no status text names the status", async () => {
  const fetch = async () => new Response(JSON.stringify({ error: "too_big" }), { status: 413, statusText: "" });
  await queuePhoto(store, on(), jpeg());
  await uploadPhotos(store, createApi({ fetch, token: () => "t" }));
  expect((await refusedPhotos(store))[0]!.refused).toBe("refused with HTTP 413");
});

test("a refusal with no message from the server names the status", async () => {
  const fetch = async () =>
    new Response("<html>Too big</html>", { status: 413, statusText: "Request Entity Too Large" });
  await queuePhoto(store, on(), jpeg());
  await uploadPhotos(store, createApi({ fetch, token: () => "t" }));
  expect((await refusedPhotos(store))[0]!.refused).toBe("refused with HTTP 413");
});

test("the server's record of a photo is read from state, and removing it is an event", async () => {
  const added: ServerEvent = {
    id: "01000000000000000000000009",
    entity_type: "item",
    entity_id: tent,
    type: "photo_added",
    actor_id: "alice",
    device_id: "server",
    device_seq: 1,
    occurred_at: T0 - 1000,
    clock_offset: 0,
    effective_at: T0 - 1000,
    received_at: T0,
    seq: 1,
    payload: { photo_id: PHOTO, content_type: "image/jpeg", size: 123 },
  };
  await store.receive([added], 1);
  expect(photosOf(store.state, on())).toEqual([
    { id: PHOTO, content_type: "image/jpeg", size: 123, actor_id: "alice", at: T0 - 1000 },
  ]);

  await expect(removePhoto(store, on(), "01000000000000000000000BBB")).rejects.toThrow("no such photo");
  await removePhoto(store, on(), PHOTO);
  expect(store.pending.at(-1)).toMatchObject({ type: "photo_removed", payload: { photo_id: PHOTO } });
  expect(photosOf(store.state, on())).toEqual([]);
});
