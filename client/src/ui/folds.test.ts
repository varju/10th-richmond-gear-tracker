import { expect, test } from "vitest";
import { refines } from "./folds";

test("a query typed on or deleted back refines the last", () => {
  expect(refines({ query: "3x", filter: {} }, { query: "3x3", filter: {} })).toBe(true);
  expect(refines({ query: "3x3", filter: {} }, { query: "3x", filter: {} })).toBe(true);
  expect(refines({ query: "Tent", filter: {} }, { query: " tent", filter: {} })).toBe(true);
  expect(refines({ query: "", filter: { status: "out" } }, { query: "tent", filter: { status: "out" } })).toBe(true);
});

test("another query or filter does not", () => {
  expect(refines({ query: "tent", filter: {} }, { query: "stove", filter: {} })).toBe(false);
  expect(refines({ query: "tent", filter: {} }, { query: "tent", filter: { status: "out" } })).toBe(false);
});
