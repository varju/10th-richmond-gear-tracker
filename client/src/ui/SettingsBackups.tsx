import { type FormEvent, useCallback, useEffect, useState } from "react";
import { type Api, ApiError, type Backups, Offline } from "../lib/api";
import { isHttpsLink } from "../lib/install";
import { activeUsers } from "../lib/inventory";
import type { Store } from "../lib/store";
import { localMinute } from "../lib/time";
import { useStore } from "../useStore";
import { Page } from "./Page";

interface Props {
  store: Store;
  api: Api;
}

function describe(e: unknown): string {
  if (e instanceof Offline) return "Needs a connection. Off-site copies are reported to the server, not this device.";
  if (e instanceof ApiError) return e.message;
  throw e;
}

/**
 * When the host last copied the backups off-site, and where, linked when the host gave a link (FR-SET-15, FR-SET-21), and which Admins are mailed
 * when copies stop, after how many hours (FR-SET-16, FR-SET-17). The host reports each copy from the
 * command line; nothing here records one. Online only: it reads from the server.
 */
export function SettingsBackups({ store, api }: Props) {
  useStore(store);
  const [backups, setBackups] = useState<Backups | null>(null);
  const [chosen, setChosen] = useState<Set<string>>(new Set());
  const [hours, setHours] = useState(36);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [said, setSaid] = useState<string | null>(null);

  const take = useCallback((loaded: Backups) => {
    setBackups(loaded);
    setChosen(new Set(loaded.recipients.map((r) => r.id)));
    setHours(loaded.stale_hours);
  }, []);

  const load = useCallback(async () => {
    setError(null);
    try {
      take((await api.backups()).data.backups);
    } catch (e) {
      setError(describe(e));
    }
  }, [api, take]);

  const admin = store.admin;
  useEffect(() => {
    if (admin) void load();
  }, [admin, load]);

  if (!admin) {
    return (
      <Page title="Not found" back="/settings">
        <p>Admins only.</p>
      </Page>
    );
  }

  const admins = activeUsers(store.state).filter((u) => store.state.user?.[u.id]?.role === "admin");

  async function act(call: () => Promise<string>) {
    setBusy(true);
    setError(null);
    setSaid(null);
    try {
      setSaid(await call());
    } catch (e) {
      setError(describe(e));
    } finally {
      setBusy(false);
    }
  }

  async function save(e: FormEvent) {
    e.preventDefault();
    await act(async () => {
      take((await api.saveBackups([...chosen], hours)).data.backups);
      return "Saved.";
    });
  }

  function tick(id: string, checked: boolean) {
    const next = new Set(chosen);
    if (checked) next.add(id);
    else next.delete(id);
    setChosen(next);
  }

  return (
    <Page title="Backups" back="/settings">
      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
      {said && <p role="status">{said}</p>}
      <h3 className="section">Last off-site copy</h3>
      {backups === null ? (
        <p className="muted small">Loading…</p>
      ) : backups.sent_at === null ? (
        <p>None reported yet. Nothing is mailed until the host reports its first copy.</p>
      ) : (
        <p>
          {localMinute(backups.sent_at)} to{" "}
          {backups.destination_url && isHttpsLink(backups.destination_url) ? (
            <a href={backups.destination_url} target="_blank" rel="noopener noreferrer">
              {backups.destination}
            </a>
          ) : (
            backups.destination
          )}
        </p>
      )}
      {backups?.overdue && <p className="error">None in the last {backups.stale_hours} hours.</p>}
      <form onSubmit={save} aria-label="Backup alerts">
        <fieldset>
          <legend>Mail when copies stop</legend>
          {admins.map((u) => (
            <label className="check" key={u.id}>
              <input type="checkbox" checked={chosen.has(u.id)} onChange={(e) => tick(u.id, e.target.checked)} />
              <span>{u.name}</span>
            </label>
          ))}
        </fieldset>
        <label>
          <span>Hours without a copy</span>
          <input
            type="number"
            min={1}
            max={720}
            inputMode="numeric"
            value={hours}
            onChange={(e) => setHours(Number.parseInt(e.target.value, 10) || 0)}
            required
          />
        </label>
        <p className="muted small">
          Each is mailed once, through the account under Mail, and again only after copies start and then stop again.
        </p>
        <button type="submit" className="primary" disabled={busy || backups === null || hours < 1 || hours > 720}>
          Save
        </button>
      </form>
    </Page>
  );
}
