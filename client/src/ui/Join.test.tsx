import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { IDBFactory } from "fake-indexeddb";
import { beforeEach, expect, test, vi } from "vitest";
import * as act from "../lib/actions";
import { createApi } from "../lib/api";
import { openDb } from "../lib/db";
import { navigate } from "../lib/router";
import { Store } from "../lib/store";
import { Join } from "./Join";

// An invite or reset link lands here signed out (FR-USR-12).
const T0 = 1_756_684_800_000;
let store: Store;
let bodies: { token: string; password: string; device_id: string }[];

let joinBodies: { link: string; name: string; email: string; password: string; device_id: string }[];

const fetchFake = async (input: string | URL | Request, init?: RequestInit): Promise<Response> => {
  const path = new URL(String(input), "http://x").pathname;
  const json = (body: object, status = 200) => new Response(JSON.stringify({ ...body, server_time: T0 }), { status });
  if (path === "/join") {
    const body = JSON.parse(String(init?.body)) as {
      link: string;
      name: string;
      email: string;
      password: string;
      device_id: string;
    };
    joinBodies.push(body);
    if (body.email === "taken@example.org") {
      return json({ error: "conflict", message: "an account with that email already exists; sign in instead" }, 409);
    }
    if (body.link !== "GOOD") return json({ error: "unauthorized", message: "this link is not valid" }, 401);
    return json({ token: "session", user: { id: "cal", name: body.name, role: "user", active: true } });
  }
  if (path !== "/auth/redeem") return json({ error: "not_found", message: path }, 404);
  const body = JSON.parse(String(init?.body)) as { token: string; password: string; device_id: string };
  bodies.push(body);
  if (body.password === "password123")
    return json({ error: "common_password", message: "this password is too common; choose another" }, 400);
  if (body.token === "USED_INVITE")
    return json({ error: "invite_used", message: "you already have an account; sign in instead" }, 401);
  if (body.token === "USED_RESET")
    return json(
      {
        error: "reset_used",
        message:
          "this reset link no longer works; sign in with a password you set from another link, or ask an Admin for a new one",
      },
      401,
    );
  if (body.token !== "GOOD") return json({ error: "unauthorized", message: "this link is not valid" }, 401);
  return json({ token: "session", user: { id: "bea", name: "Bea", role: "user", active: true } });
};

beforeEach(async () => {
  bodies = [];
  joinBodies = [];
  store = await Store.open(await openDb("join", new IDBFactory()), () => T0);
});

const user = userEvent.setup();
const mount = () => {
  const onJoined = vi.fn();
  render(
    <Join store={store} api={createApi({ fetch: fetchFake, token: () => store.meta.token })} onJoined={onJoined} />,
  );
  return onJoined;
};

test("a good link sets the password and signs this device in", async () => {
  navigate("/join?token=GOOD");
  const onJoined = mount();
  await user.type(screen.getByLabelText("New password"), "battery staple");
  await user.type(screen.getByLabelText("Again"), "battery staple");
  await user.click(screen.getByRole("button", { name: "Set password and sign in" }));

  await waitFor(() => expect(onJoined).toHaveBeenCalled());
  expect(bodies).toEqual([{ token: "GOOD", password: "battery staple", device_id: store.meta.device_id }]);
  expect(store.meta.token).toBe("session");
  expect(store.meta.user?.name).toBe("Bea");
});

test("short or mismatched passwords never reach the server", async () => {
  navigate("/join?token=GOOD");
  mount();
  await user.type(screen.getByLabelText("New password"), "short");
  await user.type(screen.getByLabelText("Again"), "short");
  await user.click(screen.getByRole("button", { name: "Set password and sign in" }));
  expect(screen.getByRole("alert")).toHaveTextContent("at least 8 characters");
  expect(screen.getByLabelText("New password")).toBeInvalid();

  await user.type(screen.getByLabelText("New password"), "-enough");
  expect(screen.getByLabelText("New password")).not.toBeInvalid();
  await user.click(screen.getByRole("button", { name: "Set password and sign in" }));
  expect(screen.getByRole("alert")).toHaveTextContent("differ");
  expect(screen.getByLabelText("Again")).toBeInvalid();
  expect(bodies).toEqual([]);
});

test("a spent or made-up link shows the server's reason", async () => {
  navigate("/join?token=OLD");
  mount();
  await user.type(screen.getByLabelText("New password"), "battery staple");
  await user.type(screen.getByLabelText("Again"), "battery staple");
  await user.click(screen.getByRole("button", { name: "Set password and sign in" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("this link is not valid");
  expect(store.meta.token).toBeUndefined();
});

test("a spent invite says the account exists, and offers sign in", async () => {
  navigate("/join?token=USED_INVITE");
  mount();
  await user.type(screen.getByLabelText("New password"), "battery staple");
  await user.type(screen.getByLabelText("Again"), "battery staple");
  await user.click(screen.getByRole("button", { name: "Set password and sign in" }));

  expect(await screen.findByText(/already have an account/)).toBeInTheDocument();
  expect(screen.queryByLabelText("New password")).not.toBeInTheDocument();
  await user.click(screen.getByRole("link", { name: "Sign in" }));
  expect(location.pathname).toBe("/");
});

test("a spent reset link says to sign in with the other link's password, then ask an Admin, with no form left to retry", async () => {
  navigate("/join?token=USED_RESET");
  mount();
  await user.type(screen.getByLabelText("New password"), "battery staple");
  await user.type(screen.getByLabelText("Again"), "battery staple");
  await user.click(screen.getByRole("button", { name: "Set password and sign in" }));

  expect(await screen.findByRole("alert")).toHaveTextContent(
    "This reset link no longer works. If you set a password with another link, sign in with that one. Otherwise, ask an Admin for a new link.",
  );
  expect(screen.getByRole("link", { name: "Sign in" })).toBeInTheDocument();
  expect(screen.queryByLabelText("New password")).not.toBeInTheDocument();
});

test("signed in already, an invite or reset link goes straight home", async () => {
  await store.setMeta({ token: "t", user: { id: "alice", name: "Alice", role: "admin", active: true } });
  navigate("/join?token=GOOD");
  mount();
  await waitFor(() => expect(location.pathname).toBe("/"));
});

// --- the iPhone app, where a tapped link opens here and not in Safari ------------------------

const ALICE = { id: "alice", name: "Alice", role: "admin", active: true } as const;

const mountInApp = () => {
  const signOut = vi.fn(async () => {
    await store.setMeta({ token: undefined, user: undefined });
  });
  render(
    <Join
      store={store}
      api={createApi({ fetch: fetchFake, token: () => store.meta.token })}
      onJoined={() => undefined}
      onSignOut={signOut}
      native
    />,
  );
  return signOut;
};

test("in the app, signed in already, a link says who is signed in and offers to sign out", async () => {
  await store.setMeta({ token: "t", user: ALICE });
  navigate("/join?link=GOOD");
  const signOut = mountInApp();
  expect(screen.getByText(/signed in as Alice/)).toBeInTheDocument();
  expect(location.pathname).toBe("/join");
  await user.click(screen.getByRole("button", { name: "Sign out and use the link" }));
  expect(signOut).toHaveBeenCalled();
  await waitFor(() => expect(store.meta.token).toBeUndefined());
  expect(location.search).toBe("?link=GOOD");
});

test("in the app, staying signed in goes home", async () => {
  await store.setMeta({ token: "t", user: ALICE });
  navigate("/join?token=GOOD");
  const signOut = mountInApp();
  await user.click(screen.getByRole("link", { name: "Stay signed in" }));
  expect(location.pathname).toBe("/");
  expect(signOut).not.toHaveBeenCalled();
  expect(store.meta.token).toBe("t");
});

test("in the app, unsent records keep the person signed in", async () => {
  await store.setMeta({ token: "t", user: ALICE });
  await act.createItem(store, { name: "Tent" });
  navigate("/join?token=GOOD");
  mountInApp();
  expect(screen.getByRole("button", { name: "Sign out and use the link" })).toBeDisabled();
  expect(screen.getByText(/after your unsent records are sent/)).toBeInTheDocument();
});

// --- a standing join link, told apart by ?link= (FR-USR-19) --------------------------------

test("a standing join link asks for a name and email too, and signs this device in", async () => {
  navigate("/join?link=GOOD");
  const onJoined = mount();
  await user.type(screen.getByLabelText("Name"), "Cal");
  await user.type(screen.getByLabelText("Email"), "cal@example.org");
  await user.type(screen.getByLabelText("New password"), "battery staple");
  await user.type(screen.getByLabelText("Again"), "battery staple");
  await user.click(screen.getByRole("button", { name: "Set password and sign in" }));

  await waitFor(() => expect(onJoined).toHaveBeenCalled());
  expect(joinBodies).toEqual([
    {
      link: "GOOD",
      name: "Cal",
      email: "cal@example.org",
      password: "battery staple",
      device_id: store.meta.device_id,
    },
  ]);
  expect(store.meta.token).toBe("session");
  expect(store.meta.user?.name).toBe("Cal");
});

test("a standing link cannot be submitted before a name and email are filled in", async () => {
  navigate("/join?link=GOOD");
  mount();
  await user.type(screen.getByLabelText("New password"), "battery staple");
  await user.type(screen.getByLabelText("Again"), "battery staple");
  expect(screen.getByRole("button", { name: "Set password and sign in" })).toBeDisabled();
});

test("an email already in use shows the message with a Sign in button", async () => {
  navigate("/join?link=GOOD");
  mount();
  await user.type(screen.getByLabelText("Name"), "Cal");
  await user.type(screen.getByLabelText("Email"), "taken@example.org");
  await user.type(screen.getByLabelText("New password"), "battery staple");
  await user.type(screen.getByLabelText("Again"), "battery staple");
  await user.click(screen.getByRole("button", { name: "Set password and sign in" }));

  expect(await screen.findByText(/already have an account/)).toBeInTheDocument();
  expect(screen.queryByLabelText("New password")).not.toBeInTheDocument();
  await user.click(screen.getByRole("link", { name: "Sign in" }));
  expect(location.pathname).toBe("/");
});

test("a spent or made-up standing link shows the server's reason, not the conflict screen", async () => {
  navigate("/join?link=OLD");
  mount();
  await user.type(screen.getByLabelText("Name"), "Cal");
  await user.type(screen.getByLabelText("Email"), "cal@example.org");
  await user.type(screen.getByLabelText("New password"), "battery staple");
  await user.type(screen.getByLabelText("Again"), "battery staple");
  await user.click(screen.getByRole("button", { name: "Set password and sign in" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("this link is not valid");
});

test("a standing link offers a subtle way to log in instead, for a member without an account form", async () => {
  navigate("/join?link=GOOD");
  mount();
  await user.click(screen.getByRole("link", { name: "Log in" }));
  expect(location.pathname).toBe("/");
});

test("a standing link opened while already signed in on this device goes straight home", async () => {
  await store.setMeta({ token: "t", user: { id: "alice", name: "Alice", role: "admin", active: true } });
  navigate("/join?link=GOOD");
  mount();
  await waitFor(() => expect(location.pathname).toBe("/"));
});

test("a common password is refused, and says so next to the password (NFR-SEC-22)", async () => {
  navigate("/join?token=GOOD");
  const onJoined = mount();
  await user.type(screen.getByLabelText("New password"), "password123");
  await user.type(screen.getByLabelText("Again"), "password123");
  await user.click(screen.getByRole("button", { name: "Set password and sign in" }));

  expect(await screen.findByRole("alert")).toHaveTextContent("This password is too common. Choose another.");
  expect(screen.getByLabelText("New password")).toBeInvalid();
  expect(onJoined).not.toHaveBeenCalled();
});

test("a password over the server's cap never reaches it (NFR-SEC-21)", async () => {
  navigate("/join?token=GOOD");
  mount();
  const long = "x".repeat(257);
  await user.click(screen.getByLabelText("New password"));
  await user.paste(long);
  await user.click(screen.getByLabelText("Again"));
  await user.paste(long);
  await user.click(screen.getByRole("button", { name: "Set password and sign in" }));

  expect(screen.getByRole("alert")).toHaveTextContent("at most 256 characters");
  expect(bodies).toEqual([]);
});
