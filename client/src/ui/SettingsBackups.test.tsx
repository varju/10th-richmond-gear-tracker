import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, test } from "vitest";
import type { ServerEvent } from "../lib/api";
import { type Backups, createApi } from "../lib/api";
import type { Store } from "../lib/store";
import { openStore } from "./codeTestKit";
import { SettingsBackups } from "./SettingsBackups";

// The Backups screen (FR-SET-15 to FR-SET-17). A fake server answers.
const T0 = 1_756_684_800_000;
let store: Store;
let calls: string[];
let puts: unknown[];
let backups: Backups;
let down: boolean;

const fetchFake = async (input: string | URL | Request, init?: RequestInit): Promise<Response> => {
  if (down) throw new TypeError("offline");
  const path = new URL(String(input), "http://x").pathname;
  const method = init?.method ?? "GET";
  calls.push(`${method} ${path}`);
  const json = (body: object, status = 200) => new Response(JSON.stringify({ ...body, server_time: T0 }), { status });
  if (path === "/backups" && method === "GET") return json({ backups });
  if (path === "/backups" && method === "PUT") {
    const body = JSON.parse(String(init?.body)) as { recipients: string[]; stale_hours: number };
    puts.push(body);
    backups = {
      ...backups,
      stale_hours: body.stale_hours,
      recipients: body.recipients.map((id) => ({ id, name: id })),
    };
    return json({ backups });
  }
  return json({ error: "not_found", message: path }, 404);
};

const people: [string, string, boolean][] = [
  ["alice", "admin", true],
  ["dana", "admin", true],
  ["bea", "user", true],
  ["old", "admin", false],
];

beforeEach(async () => {
  calls = [];
  puts = [];
  down = false;
  backups = {
    sent_at: T0,
    destination: "offsite:gear-tracker",
    destination_url: null,
    stale_hours: 36,
    overdue: false,
    recipients: [],
  };
  store = await openStore();
  const events = people.map(
    ([id, role, active], i): ServerEvent => ({
      id: `0100000000000000000000${String(i + 1).padStart(4, "0")}`,
      entity_type: "user",
      entity_id: id,
      type: "created",
      actor_id: "server",
      device_id: "server",
      device_seq: i + 1,
      occurred_at: T0,
      clock_offset: 0,
      effective_at: T0,
      received_at: T0,
      seq: i + 1,
      payload: { name: id.charAt(0).toUpperCase() + id.slice(1), role, active },
    }),
  );
  await store.receive(events, events.length);
});

const user = userEvent.setup();
const mount = () => render(<SettingsBackups store={store} api={createApi({ fetch: fetchFake, token: () => "t" })} />);

test("shows the last copy and where it went", async () => {
  mount();
  expect(await screen.findByText(/offsite:gear-tracker/)).toBeInTheDocument();
});

test("links where it went when the host gave a link (FR-SET-21)", async () => {
  backups = { ...backups, destination_url: "https://drive.example.org/f/abc" };
  mount();
  const link = await screen.findByRole("link", { name: "offsite:gear-tracker" });
  expect(link).toHaveAttribute("href", "https://drive.example.org/f/abc");
  expect(link).toHaveAttribute("target", "_blank");
  expect(link).toHaveAttribute("rel", "noopener noreferrer");
});

test("shows where it went as text without a link", async () => {
  mount();
  await screen.findByText(/offsite:gear-tracker/);
  expect(screen.queryByRole("link", { name: "offsite:gear-tracker" })).toBeNull();
});

test("shows a link that is not https as text", async () => {
  backups = { ...backups, destination_url: "javascript:alert(1)" };
  mount();
  await screen.findByText(/offsite:gear-tracker/);
  expect(screen.queryByRole("link", { name: "offsite:gear-tracker" })).toBeNull();
});

test("says when none has been reported", async () => {
  backups = { ...backups, sent_at: null, destination: "" };
  mount();
  expect(await screen.findByText(/None reported yet\./)).toBeInTheDocument();
});

test("says when copies are overdue", async () => {
  backups = { ...backups, overdue: true };
  mount();
  expect(await screen.findByText("None in the last 36 hours.")).toBeInTheDocument();
});

test("lists only active Admins to choose from", async () => {
  mount();
  await screen.findByText(/offsite:gear-tracker/);
  expect(screen.getByRole("checkbox", { name: "Alice" })).toBeInTheDocument();
  expect(screen.getByRole("checkbox", { name: "Dana" })).toBeInTheDocument();
  expect(screen.queryByRole("checkbox", { name: "Bea" })).not.toBeInTheDocument();
  expect(screen.queryByRole("checkbox", { name: "Old" })).not.toBeInTheDocument();
});

test("Save sends the chosen Admins and hours", async () => {
  mount();
  await screen.findByText(/offsite:gear-tracker/);
  await user.click(screen.getByRole("checkbox", { name: "Dana" }));
  const hours = screen.getByLabelText("Hours without a copy");
  await user.clear(hours);
  await user.type(hours, "48");
  await user.click(screen.getByRole("button", { name: "Save" }));
  expect(await screen.findByText("Saved.")).toBeInTheDocument();
  expect(puts).toEqual([{ recipients: ["dana"], stale_hours: 48 }]);
});

test("needs a connection", async () => {
  down = true;
  mount();
  expect(await screen.findByText(/Needs a connection/)).toBeInTheDocument();
});

test("not for users", async () => {
  await store.setMeta({ user: { id: "bea", name: "Bea", role: "user", active: true } });
  mount();
  expect(screen.getByRole("heading", { name: "Not found" })).toBeInTheDocument();
  expect(calls).toEqual([]);
});
