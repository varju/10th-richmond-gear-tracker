import { afterEach, expect, test, vi } from "vitest";
import { startSwipe } from "./swipe";
import { unsaved } from "./unsaved";

const settle = () => new Promise<void>((r) => queueMicrotask(r));

let stop = () => {};
afterEach(() => {
  stop();
  unsaved.unregister("form");
});

function start(impl: () => Promise<unknown> = async () => undefined, native = true) {
  const nativePromise = vi.fn(impl);
  stop = startSwipe({ nativePromise } as unknown as NonNullable<typeof window.Capacitor>, native);
  return nativePromise;
}

test("a draft turns the swipe off, and finishing it turns it back on", async () => {
  const native = start();
  expect(native).toHaveBeenLastCalledWith("SwipePlugin", "set", { on: true });
  unsaved.register("form", {});
  await settle();
  expect(native).toHaveBeenLastCalledWith("SwipePlugin", "set", { on: false });
  unsaved.unregister("form");
  await settle();
  expect(native).toHaveBeenLastCalledWith("SwipePlugin", "set", { on: true });
  expect(native).toHaveBeenCalledTimes(3);
});

test("the dialog opening and closing sends nothing more", async () => {
  const native = start();
  unsaved.register("form", {});
  await settle();
  unsaved.ask(() => {});
  unsaved.cancel();
  await settle();
  expect(native).toHaveBeenCalledTimes(2);
});

test("on the web, nothing is sent", () => {
  const native = start(async () => undefined, false);
  unsaved.register("form", {});
  expect(native).not.toHaveBeenCalled();
});

test("a build without the plugin is not an error", async () => {
  const native = start(() => Promise.reject(new Error("no plugin")));
  unsaved.register("form", {});
  await settle();
  await Promise.resolve();
  expect(native).toHaveBeenCalledTimes(2);
});

test("a draft already open at start turns the swipe off at once", () => {
  unsaved.register("form", {});
  const native = start();
  expect(native).toHaveBeenCalledExactlyOnceWith("SwipePlugin", "set", { on: false });
});

test("a draft whose save state changes sends nothing more", async () => {
  const native = start();
  unsaved.register("form", {});
  await settle();
  unsaved.unregister("form");
  unsaved.register("form", { canSave: false });
  await settle();
  expect(native).toHaveBeenCalledTimes(2);
  expect(native).toHaveBeenLastCalledWith("SwipePlugin", "set", { on: false });
});

test("nothing is sent once stopped", async () => {
  const native = start();
  stop();
  unsaved.register("form", {});
  await settle();
  expect(native).toHaveBeenCalledTimes(1);
});

test("a look already queued is dropped once stopped", async () => {
  const native = start();
  unsaved.register("form", {});
  stop();
  await settle();
  expect(native).toHaveBeenCalledTimes(1);
});
