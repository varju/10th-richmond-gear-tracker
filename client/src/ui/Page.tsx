import { type ReactNode, useEffect, useState } from "react";
import { flushSync } from "react-dom";
import { useWide } from "../lib/wide";
import { guard, leaveBack } from "../lib/unsaved";
import { navigate, useRoute } from "../lib/router";
import { useShell } from "../shell";
import { Sections } from "./Sections";
import { RouteLink } from "./RouteLink";

interface Props {
  title: string;
  /** Where back goes on a cold load, when there is no in-app history. None means no back button. */
  back?: string;
  children: ReactNode;
  /** Buttons for the lower half of the screen (NFR-USE-03). */
  actions?: ReactNode;
  /** Told when the phone menu covers the body, for what must not run unseen. */
  onMenu?: (covered: boolean) => void;
}

/**
 * Every screen: header, scrolling body, actions at the thumb. The header
 * carries a house and a search (off Home), back where there is a step back, the title
 * (which also goes home), and the menu button. The desk keeps the sections in
 * its sidebar instead, so its header has neither house nor menu.
 */
export function Page({ title, back, children, actions, onMenu }: Props) {
  const { store } = useShell();
  const wide = useWide();
  const route = useRoute();
  const [open, setOpen] = useState(false);
  const menu = Boolean(store) && !wide;
  const covered = menu && open;
  useEffect(() => onMenu?.(covered), [covered, onMenu]);

  // A link followed from the menu must land on that screen with the menu closed.
  const search = route.query.toString();
  useEffect(() => setOpen(false), [route.path, search]);

  const searchHome = () =>
    guard(() => {
      flushSync(() => {
        setOpen(false);
        navigate("/");
      });
      document.querySelector<HTMLInputElement>("main input[type=search]")?.focus();
    });

  return (
    <>
      <header>
        {menu && route.path !== "/" && (
          <RouteLink className="home" to="/" aria-label="Home">
            ⌂
          </RouteLink>
        )}
        {back !== undefined && (
          <button className="back" type="button" onClick={() => leaveBack(back)} aria-label="Back">
            ‹
          </button>
        )}
        {store ? (
          <h1>
            <RouteLink
              className="title"
              to="/"
              go={
                open
                  ? () => {
                      setOpen(false);
                      navigate("/", route.path === "/");
                    }
                  : undefined
              }
            >
              {title}
            </RouteLink>
          </h1>
        ) : (
          <h1>{title}</h1>
        )}
        {menu && route.path !== "/" && (
          <button className="search" type="button" onClick={searchHome} aria-label="Search all gear">
            <svg
              viewBox="0 0 24 24"
              width="22"
              height="22"
              fill="none"
              stroke="currentColor"
              strokeWidth="2.5"
              aria-hidden="true"
            >
              <circle cx="10" cy="10" r="6.5" />
              <path d="M15 15l6 6" strokeLinecap="round" />
            </svg>
          </button>
        )}
        {menu && (
          <button
            className="corner"
            type="button"
            onClick={() => setOpen((o) => !o)}
            aria-label={open ? "Close menu" : "Menu"}
          >
            {open ? "✕" : "☰"}
          </button>
        )}
      </header>
      {/* The body stays mounted behind the menu, so its drafts survive; a link that leaves asks. */}
      <main className={covered ? "behind-menu" : undefined}>
        {covered && <Sections store={store!} layout="menu" onClose={() => setOpen(false)} />}
        {children}
      </main>
      {actions && <div className="actions">{actions}</div>}
    </>
  );
}
