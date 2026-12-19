import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, test } from "vitest";
import * as act from "../lib/actions";
import { codeStatus, currentCode } from "../lib/inventory";
import { navigate } from "../lib/router";
import type { Store } from "../lib/store";
import { Bind } from "./Bind";
import { openStore, printCodes } from "./codeTestKit";

let store: Store;
let tent: string;
let stove: string;

beforeEach(async () => {
  store = await openStore();
  await printCodes(store, ["AAAAAAAAAA", "BBBBBBBBBB"]);
  const cold = await act.createLocation(store, "Cold locker");
  tent = await act.createItem(store, { name: "Tent", home_location_id: cold, sub_location: "shelf 4" });
  stove = await act.createItem(store, { name: "Stove" });
  await act.bindCode(store, "AAAAAAAAAA", tent);
});

test("picking an item without a code binds straight away", async () => {
  const user = userEvent.setup();
  navigate("/bind/BBBBBBBBBB");
  render(<Bind store={store} code="BBBBBBBBBB" />);
  await user.type(screen.getByLabelText("Search items"), "sto");
  expect(screen.queryByText("Tent")).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: /Stove/ }));
  await waitFor(() => expect(location.pathname).toBe(`/items/${stove}`));
  expect(currentCode(store.state, stove)?.id).toBe("BBBBBBBBBB");
});

test("an item that already has a code asks before adding another (FR-TAG-20)", async () => {
  const user = userEvent.setup();
  navigate("/bind/BBBBBBBBBB");
  render(<Bind store={store} code="BBBBBBBBBB" />);
  await user.click(screen.getByRole("button", { name: /Tent/ }));
  expect(screen.getByRole("button", { name: /Add another QR code to it\?/ })).toBeInTheDocument();
  expect(screen.getByText("Tent")).toBeVisible();
  expect(screen.queryByText(/AAAAAAAAAA/)).not.toBeInTheDocument(); // FR-TAG-17
  expect(currentCode(store.state, tent)?.id).toBe("AAAAAAAAAA");

  await user.click(screen.getByRole("button", { name: /Add another QR code to it\?/ }));
  await waitFor(() => expect(location.pathname).toBe(`/items/${tent}`));
  expect(currentCode(store.state, tent)?.id).toBe("BBBBBBBBBB");
  expect(codeStatus(store.state, "AAAAAAAAAA")).toBe("assigned");
});

test("the list marks the items that already have a code (FR-TAG-22)", () => {
  navigate("/bind/BBBBBBBBBB");
  render(<Bind store={store} code="BBBBBBBBBB" />);
  expect(screen.getByRole("button", { name: /Tent/ })).toHaveTextContent("Has a QR code");
  expect(screen.getByRole("button", { name: /Stove/ })).not.toHaveTextContent("Has a QR code");
});

test("a pool is offered too, and can take a code the same way (FR-TAG-15)", async () => {
  const bowls = await act.createPool(store, { name: "Bowls" }, 20);
  const user = userEvent.setup();
  navigate("/bind/BBBBBBBBBB");
  render(<Bind store={store} code="BBBBBBBBBB" />);
  await user.type(screen.getByLabelText("Search items"), "bowl");
  await user.click(screen.getByRole("button", { name: /Bowls/ }));
  await waitFor(() => expect(location.pathname).toBe(`/items/${bowls}`));
  expect(currentCode(store.state, bowls)?.id).toBe("BBBBBBBBBB");
});

test("a code that is no longer free says why", async () => {
  navigate("/bind/AAAAAAAAAA");
  render(<Bind store={store} code="AAAAAAAAAA" />);
  expect(screen.getByText("Already on Tent.")).toBeInTheDocument();
  expect(screen.queryByLabelText("Search items")).not.toBeInTheDocument();
});
