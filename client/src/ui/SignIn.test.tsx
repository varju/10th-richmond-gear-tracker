import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { createApi } from "../lib/api";
import { BASE } from "../lib/router";
import { openStore } from "./codeTestKit";
import { SignIn } from "./SignIn";

test("the sign-in screen links to the privacy policy, under the app's path (FR-PUB-07)", async () => {
  const store = await openStore();
  const api = createApi({ fetch: async () => new Response("{}"), now: () => 0 });
  render(<SignIn store={store} api={api} onSignedIn={() => {}} />);

  const link = screen.getByRole("link", { name: "Privacy" });
  expect(link).toHaveAttribute("href", `${location.origin}${BASE}/privacy`);
  expect(link).toHaveAttribute("target", "_blank");
  expect(link).toHaveAttribute("rel", "noopener");
});

async function refusedWith(error: string, message: string) {
  const store = await openStore();
  const fetch = async () => new Response(JSON.stringify({ error, message, server_time: 0 }), { status: 429 });
  render(<SignIn store={store} api={createApi({ fetch, now: () => 0 })} onSignedIn={() => {}} />);
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Email"), "bea@example.org");
  await user.type(screen.getByLabelText("Password"), "wrong guess");
  await user.click(screen.getByRole("button", { name: "Sign in" }));
  return screen.findByRole("alert");
}

test("a locked email says how long until it may try again (NFR-SEC-16)", async () => {
  expect(await refusedWith("locked", "Too many attempts. Try again in 15 minutes.")).toHaveTextContent(
    "Too many attempts. Try again in 15 minutes.",
  );
});

test("too many attempts from one address says so too (NFR-SEC-18)", async () => {
  expect(
    await refusedWith("rate_limited", "Too many attempts from this network. Try again in 4 minutes."),
  ).toHaveTextContent("Too many attempts from this network. Try again in 4 minutes.");
});

async function openForgot(fetch: typeof globalThis.fetch) {
  const store = await openStore();
  render(<SignIn store={store} api={createApi({ fetch, now: () => 0 })} onSignedIn={() => {}} />);
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("Email"), "bea@example.org");
  await user.click(screen.getByRole("button", { name: "Forgot password?" }));
  return user;
}

test("Forgot password? mails a reset link to the email typed (FR-USR-45)", async () => {
  const calls: { url: string; method?: string; body: unknown }[] = [];
  const fetch = async (url: RequestInfo | URL, init?: RequestInit) => {
    calls.push({ url: String(url), method: init?.method, body: JSON.parse(String(init?.body)) });
    return new Response(JSON.stringify({ server_time: 0 }), { status: 200 });
  };
  const user = await openForgot(fetch);

  expect(screen.getByLabelText("Email")).toHaveValue("bea@example.org");
  await user.click(screen.getByRole("button", { name: "Send" }));

  expect(await screen.findByRole("status")).toHaveTextContent(
    "If bea@example.org has an account here, a reset link is on its way.",
  );
  expect(calls).toHaveLength(1);
  expect(calls[0]?.method).toBe("POST");
  expect(calls[0]?.url).toMatch(/\/auth\/forgot-password$/);
  expect(calls[0]?.body).toEqual({ email: "bea@example.org" });
});

test("asking for a reset link with no connection says it needs one", async () => {
  const user = await openForgot(async () => {
    throw new TypeError("Failed to fetch");
  });
  await user.click(screen.getByRole("button", { name: "Send" }));

  expect(await screen.findByRole("alert")).toHaveTextContent("No connection. Asking for a reset link needs one.");
});

test("a refused reset request shows the server's words (FR-USR-47)", async () => {
  const message = "This group cannot mail reset links. Ask an Admin for one.";
  const user = await openForgot(
    async () => new Response(JSON.stringify({ error: "conflict", message, server_time: 0 }), { status: 409 }),
  );
  await user.click(screen.getByRole("button", { name: "Send" }));

  expect(await screen.findByRole("alert")).toHaveTextContent(message);
});

test("Back returns to sign in", async () => {
  const user = await openForgot(async () => new Response("{}"));
  await user.click(screen.getByRole("button", { name: "Back" }));

  expect(screen.getByRole("button", { name: "Sign in" })).toBeInTheDocument();
});

test("after Back, Return in Email still moves to Password", async () => {
  const user = await openForgot(async () => new Response("{}"));
  await user.click(screen.getByRole("button", { name: "Back" }));
  await user.click(screen.getByLabelText("Email"));
  await user.keyboard("{Enter}");

  expect(screen.getByLabelText("Password")).toHaveFocus();
});
