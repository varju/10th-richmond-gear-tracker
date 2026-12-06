/**
 * Everything this device knows, in memory and in IndexedDB.
 *
 * The data is a snapshot plus the events after it (FR-OFF-14). State is
 * replayed from those on every change; 500 items make that cheap. IndexedDB is
 * written through on change, and read by open() and reload() (see
 * architecture.md, "In memory").
 */
import type { CalendarEvent, OutgoingEvent, ServerEvent, User } from "./api";
import { RETENTION_MS } from "./clock";
import { done, req } from "./db";
import { apply, type Fields, KNOWN_EVENT_TYPES, replay, type ReplayEvent, replayOrder, type State } from "./replay";
import { afterMove, type SessionMeta } from "./session";
import { newUlid } from "./ulid";

export const SESSION_KEYS = [
  "session_event",
  "session_event_at",
  "session_reservation_id",
  "session_waiting",
  "session_waiting_user",
] as const;

/**
 * A move made in the plain session. `event` is the event it stamped; a return stamps none and leaves it out.
 * `waits` is a check-out made before the session's event was answered. `supersedes` is the movement a
 * transfer replaces. `ends` are the waiting check-outs a return or a correction by hand settles. `splits`
 * is the waiting pool check-out whose lot a send-home or return from home splits.
 */
export type MoveSession = {
  event?: string | null;
  waits?: boolean;
  supersedes?: string;
  ends?: string[];
  splits?: string;
};

/** no: waiting to push. yes: the server has it. rejected: the server refused it; kept for the record, not replayed. */
export type Sent = "no" | "yes" | "rejected";

export interface StoredEvent extends ReplayEvent {
  occurred_at: number;
  clock_offset: number;
  sent: Sent;
  seq?: number;
  received_at?: number;
  reason?: string;
  /** Already inside the snapshot: kept as history, never replayed. */
  folded?: boolean;
}

export interface Meta {
  device_id: string;
  device_seq: number;
  clock_offset: number;
  cursor?: number;
  /** The cursor the snapshot holds everything up to. Absent on a snapshot taken by an older build. */
  snapshot_cursor?: number;
  /** The log the snapshot and cursor came from. A cursor without one predates this field and cannot be trusted. */
  log_id?: string;
  /** Which shape of snapshot this device holds. Older than SNAPSHOT_VERSION, it is fetched again. */
  snapshot_version?: number;
  /** The event name scans are for, until changed or cleared (FR-OUT-05). A device setting, not a record. */
  session_event?: string;
  /** Written by older builds when packing started (FR-RES-02). While set, `eventAsked` treats the
   * plain session as ended, so packing's event is never stamped as a plain one; setting the event clears it. */
  session_reservation_id?: string;
  /** When the session event was last set or answered, or a move made in it (FR-OUT-38). It ends SESSION_MS after. */
  session_event_at?: number;
  /** Check-outs made before the session's event was answered, by movement id. Absent once it is answered. */
  session_waiting?: string[];
  /** Who made the waiting check-outs. To anyone else signed in, the session has ended. */
  session_waiting_user?: string;
  /** The last measured round trip to the server, in ms. Sent with a push so the server can allow for latency. */
  round_trip_ms?: number;
  token?: string;
  user?: User;
  last_sync_at?: number;
  /** A stock check in progress (FR-RPT-09). Where the person is, and what they have scanned there. */
  stock_check?: StockCheck;
  /** The categories the last new item took, so a run of tents costs no taps. A device setting, not a record. */
  last_category_ids?: string[];
  /** Upcoming events from the calendar feeds an Admin added (FR-RES-20), refreshed on every sync.
   * Reference data the server owns, not a record made here. */
  calendar_events?: CalendarEvent[];
}

export interface StockCheck {
  location_id: string;
  sub_location?: string;
  seen: string[];
  started_at: number;
}

/** A photo taken here and not yet on the server (FR-INV-11). These bytes are the only copy until then. */
export interface QueuedPhoto {
  id: string;
  entity_type: string;
  entity_id: string;
  /** Plain bytes, not a Blob: every IndexedDB stores these the same way. */
  bytes: ArrayBuffer;
  content_type: string;
  created_at: number;
  /** The server's reason it will not take this photo. Never sent again; kept until the person discards it. */
  refused?: string;
}

export interface Recording {
  entity_type: string;
  entity_id: string;
  type: string;
  actor_id: string;
  payload: Record<string, unknown>;
}

/** Where a tab's copy of the server's log stands. */
export interface Position {
  cursor?: number;
  log_id?: string;
  snapshot_cursor?: number;
}

const SNAPSHOT_KEY = "snapshot";

/** Raise it when replay derives a field differently from old events: a stored snapshot keeps the old answer. */
export const SNAPSHOT_VERSION = 3;

/** The server's wording for a reused device_seq (events.py, `append`). Pulls out the last one it saw. */
const SEQ_COLLISION = /^device_seq \d+ is not above the last seen, (\d+)$/;

function seqCollision(reason: string): number | undefined {
  const match = SEQ_COLLISION.exec(reason);
  return match ? Number(match[1]) : undefined;
}

export class Store {
  meta!: Meta;
  private snapshot: State = {};
  state: State = {};
  /** Bumped on every change, for useSyncExternalStore. */
  version = 0;
  private listeners = new Set<() => void>();
  private events = new Map<string, StoredEvent>();
  /** The known live event, if any, sorting last (replayOrder) among those folded into `state`. */
  private frontier: ReplayEvent | undefined;
  /** Ids of the known live events already folded into `state`. Kept in step with `frontier`. */
  private applied = new Set<string>();
  private memos = new Map<string, { version: number; value: unknown }>();

  private constructor(
    private db: IDBDatabase,
    /** The clock every record is stamped with. Tests hand in their own. */
    readonly now: () => number,
  ) {}

  static async open(db: IDBDatabase, now: () => number = Date.now): Promise<Store> {
    const store = new Store(db, now);
    await store.reload();
    return store;
  }

  /** Replace what is in memory with what is stored, to pick up another tab's writes. Not safe while a sync runs, except from inside it. */
  async reload(): Promise<void> {
    const tx = this.db.transaction(["meta", "events"], "readwrite");
    const metaStore = tx.objectStore("meta");
    const [keys, values, events] = await Promise.all([
      req(metaStore.getAllKeys()),
      req(metaStore.getAll()),
      req(tx.objectStore("events").getAll() as IDBRequest<StoredEvent[]>),
    ]);
    const raw = Object.fromEntries(keys.map((k, i) => [k as string, values[i]])) as Partial<Meta> & {
      snapshot?: State;
    };
    const { snapshot = {}, ...rest } = raw;
    const meta: Meta = { device_id: newUlid(this.now()), device_seq: 0, clock_offset: 0, ...rest };
    if (!raw.device_id) metaStore.put(meta.device_id, "device_id");
    await done(tx);

    this.meta = meta;
    this.snapshot = snapshot;
    this.events = new Map(events.map((e) => [e.id, e]));
    this.recompute();
  }

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  };

  /** Events recorded here that the server has not confirmed, oldest first. */
  get pending(): StoredEvent[] {
    return [...this.events.values()].filter((e) => e.sent === "no").sort((a, b) => a.device_seq - b.device_seq);
  }

  /** Events the server refused, most recent first (Settings, "records the server refused"). */
  get rejected(): StoredEvent[] {
    return [...this.events.values()].filter((e) => e.sent === "rejected").sort((a, b) => b.occurred_at - a.occurred_at);
  }

  get items(): Record<string, Fields> {
    return this.state.item ?? {};
  }

  /**
   * Is the signed-in person an Admin?
   *
   * Read from the replayed state, not from `meta.user`, which is written once at sign-in and never
   * again. A role granted or dropped on the server arrives as a user event like any other, so this
   * follows it on the next sync instead of waiting for the person to sign out. `meta.user` is the
   * fallback for the moment before the first sync, when the state holds no user rows yet.
   */
  get admin(): boolean {
    const user = this.meta.user;
    if (!user) return false;
    const role = this.state.user?.[user.id]?.role;
    return (typeof role === "string" ? role : user.role) === "admin";
  }

  /** What this device knows happened to one entity, in replay order. History, not state: the last 90 days at most. */
  eventsFor(entity_type: string, entity_id: string): StoredEvent[] {
    return this.known.filter((e) => e.entity_type === entity_type && e.entity_id === entity_id).sort(replayOrder);
  }

  /** A known event by id. */
  knownEvent(id: string): StoredEvent | undefined {
    const e = this.events.get(id);
    return e?.sent === "rejected" ? undefined : e;
  }

  /** What one person recorded, as far as this device knows: the last 90 days at most. */
  eventsBy(actor_id: string): StoredEvent[] {
    return this.known.filter((e) => e.actor_id === actor_id);
  }

  /** `compute`'s answer under `key`, worked out once per change to the store. */
  memo<T>(key: string, compute: () => T): T {
    const hit = this.memos.get(key);
    if (hit?.version === this.version) return hit.value as T;
    const value = compute();
    this.memos.set(key, { version: this.version, value });
    return value;
  }

  /** Everything this device knows happened, in no order: the last 90 days at most. */
  get known(): StoredEvent[] {
    return [...this.events.values()].filter((e) => e.sent !== "rejected");
  }

  async setMeta(patch: Partial<Meta>): Promise<void> {
    // A non-finite offset - including undefined, from a response with no server_time to measure
    // against (see api.ts, `request`) - is never stored: it would poison every effective_at
    // computed after it. clock_offset is not optional on Meta, so this also stops `undefined`
    // from being treated as "delete the key" further down, which would leave it missing instead.
    if ("clock_offset" in patch && !Number.isFinite(patch.clock_offset)) patch = { ...patch, clock_offset: 0 };
    const tx = this.db.transaction("meta", "readwrite");
    const store = tx.objectStore("meta");
    for (const [key, value] of Object.entries(patch)) {
      if (value === undefined) store.delete(key);
      else store.put(value, key);
    }
    await done(tx);
    Object.assign(this.meta, patch);
    for (const key of Object.keys(patch) as (keyof Meta)[]) {
      if (patch[key] === undefined) delete this.meta[key];
    }
    this.notify();
  }

  /**
   * Change `keys` of the settings by what `change` makes of them as stored, in one transaction, so a
   * write from another tab in between is not lost. Returns the keys as written.
   */
  async updateMeta<K extends keyof Meta>(
    keys: readonly K[],
    change: (read: Pick<Meta, K>) => Partial<Meta>,
  ): Promise<Pick<Meta, K>> {
    const tx = this.db.transaction("meta", "readwrite");
    const store = tx.objectStore("meta");
    const values = await Promise.all(keys.map((key) => req(store.get(key))));
    const read = Object.fromEntries(keys.map((key, i) => [key, values[i]])) as Pick<Meta, K>;
    const patch = change(read);
    for (const [key, value] of Object.entries(patch)) {
      if (value === undefined) store.delete(key);
      else store.put(value, key);
    }
    await done(tx);
    const written = { ...read, ...patch } as Pick<Meta, K>;
    for (const key of new Set([...keys, ...(Object.keys(patch) as (keyof Meta)[])])) {
      const value = (written as Partial<Meta>)[key];
      if (value === undefined) delete this.meta[key];
      else Object.assign(this.meta, { [key]: value });
    }
    this.notify();
    return written;
  }

  /** Add a sighting to the stored stock check, if it is still the check `started_at` names. */
  async addSighting(startedAt: number, itemId: string): Promise<void> {
    await this.updateMeta(["stock_check"], ({ stock_check }) =>
      stock_check?.started_at === startedAt && !stock_check.seen.includes(itemId)
        ? { stock_check: { ...stock_check, seen: [...stock_check.seen, itemId] } }
        : {},
    );
  }

  /**
   * Record something that happened here. Stamped with the current clock offset (NFR-DATA-13).
   *
   * The sequence number is read from IndexedDB inside this transaction, not from the in-memory
   * copy: two tabs on the same device share one database, and reading from memory let them hand
   * out the same number, which the server then refused as a duplicate (docs/tasks.md, "Sync").
   * `session` is a move made in the plain scanning session. The session moves on by the settings
   * read in this same transaction (`afterMove`, FR-OUT-38).
   */
  async record(input: Recording, session?: MoveSession): Promise<StoredEvent> {
    const occurred_at = this.now();
    const tx = this.db.transaction(["meta", "events"], "readwrite");
    const metaStore = tx.objectStore("meta");
    const [stored, ...values] = (await Promise.all(
      ["device_seq", ...(session ? SESSION_KEYS : [])].map((key) => req(metaStore.get(key))),
    )) as [number | undefined, ...unknown[]];
    const device_seq = (stored ?? this.meta.device_seq) + 1;
    const event: StoredEvent = {
      ...input,
      id: newUlid(occurred_at),
      device_id: this.meta.device_id,
      device_seq,
      occurred_at,
      clock_offset: this.meta.clock_offset,
      effective_at: occurred_at + this.meta.clock_offset,
      sent: "no",
    };
    tx.objectStore("events").put(event);
    metaStore.put(device_seq, "device_seq");
    const read = Object.fromEntries(SESSION_KEYS.map((key, i) => [key, values[i]])) as SessionMeta;
    const next = session ? afterMove(read, session, event.id, occurred_at, this.meta.user) : undefined;
    if (next) {
      for (const key of SESSION_KEYS) {
        if (next[key] === undefined) metaStore.delete(key);
        else metaStore.put(next[key], key);
      }
    }
    await done(tx);
    this.meta.device_seq = device_seq;
    if (session) {
      const known = next ?? read;
      for (const key of SESSION_KEYS) {
        if (known[key] === undefined) delete this.meta[key];
        else Object.assign(this.meta, { [key]: known[key] });
      }
    }
    this.events.set(event.id, event);
    this.applyKnown([event]);
    return event;
  }

  /** What to send: the fields the server validates, nothing it assigns. */
  static outgoing(event: StoredEvent): OutgoingEvent {
    const { id, entity_type, entity_id, type, actor_id, device_id, device_seq, occurred_at, clock_offset, payload } =
      event;
    return { id, entity_type, entity_id, type, actor_id, device_id, device_seq, occurred_at, clock_offset, payload };
  }

  /**
   * The server's answer to a push. Unsent events stay unsent if they were not mentioned.
   *
   * A rejection for reusing a sequence number is not this device's fault (two tabs racing, or
   * data left over from before that bug was fixed): it is not marked rejected. Instead every
   * event still unsent is re-stamped with a fresh number and `retry` comes back true, so the
   * caller can push once more.
   *
   * `unidentified` counts a rejection the server sent with `id: null` (something it could not
   * even read as an object) or an id matching nothing stored here. Left silent, an event like
   * that would be pushed again forever.
   *
   * Marking `sent` changes nothing replay reads, so this never needs a state rebuild by itself -
   * except a genuine rejection, which drops an event out of the live set replay sees and so does.
   */
  async pushed(
    accepted: string[],
    rejected: { id: string | null; reason: string }[],
  ): Promise<{ retry: boolean; unidentified: number }> {
    const tx = this.db.transaction("events", "readwrite");
    const store = tx.objectStore("events");
    let lastSeen: number | undefined;
    let rebuild = false;
    let unidentified = 0;
    const ids = [...accepted, ...rejected.flatMap((r) => (r.id ? [r.id] : []))];
    const rows = new Map(
      (await Promise.all(ids.map((id) => req(store.get(id) as IDBRequest<StoredEvent | undefined>)))).flatMap((row) =>
        row ? [[row.id, row] as const] : [],
      ),
    );
    for (const id of accepted) rebuild = this.mark(store, id, rows.get(id), { sent: "yes" }) || rebuild;
    for (const { id, reason } of rejected) {
      const seen = seqCollision(reason);
      if (seen !== undefined) {
        lastSeen = lastSeen === undefined ? seen : Math.max(lastSeen, seen);
        continue;
      }
      if (id && rows.has(id)) {
        this.mark(store, id, rows.get(id), { sent: "rejected", reason });
        rebuild = true;
      } else {
        unidentified++;
      }
    }
    await done(tx);
    if (rebuild) this.recompute();
    else this.notify();
    if (lastSeen === undefined) return { retry: false, unidentified };
    await this.restamp(lastSeen);
    return { retry: true, unidentified };
  }

  /** Give every unsent event a fresh device_seq, above both `minimum` and the stored counter. */
  private async restamp(minimum: number): Promise<void> {
    const pending = this.pending;
    if (pending.length === 0) return;
    const tx = this.db.transaction(["meta", "events"], "readwrite");
    const metaStore = tx.objectStore("meta");
    const stored = (await req(metaStore.get("device_seq"))) as number | undefined;
    let seq = Math.max(minimum, stored ?? 0, this.meta.device_seq);
    const events = tx.objectStore("events");
    for (const event of pending) {
      seq += 1;
      const updated = { ...event, device_seq: seq };
      this.events.set(event.id, updated);
      events.put(updated);
    }
    metaStore.put(seq, "device_seq");
    await done(tx);
    this.meta.device_seq = seq;
    this.recompute();
  }

  /** Remove a record the server refused (Settings, "records the server refused"). */
  async discard(id: string): Promise<void> {
    const tx = this.db.transaction("events", "readwrite");
    tx.objectStore("events").delete(id);
    await done(tx);
    this.events.delete(id);
    this.recompute();
  }

  /**
   * Patches the stored row. A row another tab already took from the server (it has a seq) is left as stored,
   * and one that is gone is forgotten. Answers true if memory now differs from what replay last saw.
   */
  private mark(
    store: IDBObjectStore,
    id: string,
    event: StoredEvent | undefined,
    patch: Partial<StoredEvent>,
  ): boolean {
    if (!event) return this.events.delete(id);
    if (event.seq !== undefined && this.events.get(id)?.seq === undefined) {
      this.events.set(id, event);
      return true;
    }
    const updated = { ...event, ...patch };
    this.events.set(id, updated);
    store.put(updated);
    return false;
  }

  /**
   * Start over from a snapshot (FR-OFF-14). Unsent work survives and is replayed on top.
   *
   * The snapshot, its cursor, and the log it came from are one fact and are written in one
   * transaction: split across two, a kill between them could leave a fresh log_id over a stale
   * snapshot, and the guard that re-bootstraps a cursor with no log_id would never fire. `log_id`
   * is optional only so a test fixture with no server behind it can skip stating one.
   * With `keepHistory`, sent events stay as history, folded into the snapshot; only a `late-event`
   * asks for it, since another reason may mean the server lost them.
   * Answers false, writing nothing, if the stored cursor or log moved from `from`, or the snapshot
   * did: another tab synced meanwhile. Works on the stored events, not this tab's copy.
   */
  async bootstrap(
    snapshot: State,
    cursor: number,
    log_id?: string,
    keepHistory = false,
    from?: Position,
  ): Promise<boolean> {
    const tx = this.db.transaction(["meta", "events"], "readwrite");
    const metaStore = tx.objectStore("meta");
    if (from && (await Store.moved(metaStore, from))) return this.dropped(tx);
    const events = tx.objectStore("events");
    const kept = new Map<string, StoredEvent>();
    for (const event of await req(events.getAll() as IDBRequest<StoredEvent[]>)) {
      if (event.sent !== "yes") {
        kept.set(event.id, event);
      } else if (keepHistory) {
        const folded = { ...event, folded: true };
        events.put(folded);
        kept.set(event.id, folded);
      } else {
        events.delete(event.id);
      }
    }
    metaStore.put(snapshot, SNAPSHOT_KEY);
    metaStore.put(cursor, "cursor");
    metaStore.put(cursor, "snapshot_cursor");
    if (log_id !== undefined) metaStore.put(log_id, "log_id");
    metaStore.put(SNAPSHOT_VERSION, "snapshot_version");
    await done(tx);
    this.events = kept;
    this.snapshot = snapshot;
    this.meta.cursor = cursor;
    this.meta.snapshot_cursor = cursor;
    if (log_id !== undefined) this.meta.log_id = log_id;
    this.meta.snapshot_version = SNAPSHOT_VERSION;
    this.recompute();
    return true;
  }

  get position(): Position {
    return { cursor: this.meta.cursor, log_id: this.meta.log_id, snapshot_cursor: this.meta.snapshot_cursor };
  }

  private static async moved(metaStore: IDBObjectStore, from: Position): Promise<boolean> {
    const [cursor, log_id, snapshot_cursor] = await Promise.all([
      req(metaStore.get("cursor")),
      req(metaStore.get("log_id")),
      req(metaStore.get("snapshot_cursor")),
    ]);
    return cursor !== from.cursor || log_id !== from.log_id || snapshot_cursor !== from.snapshot_cursor;
  }

  /** Ends a transaction that wrote nothing, and takes up what the other tab stored. */
  private async dropped(tx: IDBTransaction): Promise<false> {
    await done(tx);
    await this.reload();
    return false;
  }

  /**
   * A page from pull. The server's copy of our own event replaces ours: it has the clamped time and a seq.
   * Answers false, writing nothing, if the stored cursor, log or snapshot moved from `from`: another tab may already
   * have stored, or trimmed, this page.
   */
  async receive(events: ServerEvent[], cursor: number, from?: Position): Promise<boolean> {
    const tx = this.db.transaction(["meta", "events"], "readwrite");
    if (from && (await Store.moved(tx.objectStore("meta"), from))) return this.dropped(tx);
    const store = tx.objectStore("events");
    for (const event of events) {
      const stored: StoredEvent = { ...event, sent: "yes" };
      this.events.set(event.id, stored);
      store.put(stored);
    }
    tx.objectStore("meta").put(cursor, "cursor");
    await done(tx);
    this.meta.cursor = cursor;
    this.applyKnown(events);
    return true;
  }

  /**
   * Fold history older than the retention window into the snapshot (NFR-DATA-03).
   * Only events the server has assigned a seq are folded; unsent work is never trimmed.
   * Returns how many events were folded.
   * Works on the stored snapshot and events, not this tab's copy, which another tab may have trimmed already.
   */
  async trim(now: number = this.now()): Promise<number> {
    const cutoff = now - RETENTION_MS;
    // An event of a type this build does not know is left alone rather than folded: folding it
    // would replay it (recompute does the same skip) and then delete the only copy, so a build
    // that does know the type would never see it.
    const isOld = (e: StoredEvent) =>
      e.effective_at < cutoff && (e.folded || (e.seq !== undefined && KNOWN_EVENT_TYPES.has(e.type)));
    // Checked in memory first, so a sync with nothing to fold neither reads the store nor locks it.
    if (![...this.events.values()].some(isOld)) return 0;

    const tx = this.db.transaction(["meta", "events"], "readwrite");
    const metaStore = tx.objectStore("meta");
    const events = tx.objectStore("events");
    const [stored, base, baseCursor, cursor, log_id] = (await Promise.all([
      req(events.getAll() as IDBRequest<StoredEvent[]>),
      req(metaStore.get(SNAPSHOT_KEY)),
      req(metaStore.get("snapshot_cursor")),
      req(metaStore.get("cursor")),
      req(metaStore.get("log_id")),
    ])) as [StoredEvent[], State | undefined, number | undefined, number | undefined, string | undefined];
    const old = stored.filter(isOld);
    if (old.length === 0) {
      await done(tx);
      return 0;
    }
    const fresh = old.filter((e) => !e.folded);
    const snapshot = replay(fresh, base ?? {});
    const snapshotCursor =
      baseCursor === undefined || fresh.length === 0
        ? baseCursor
        : fresh.reduce((max, e) => Math.max(max, e.seq ?? 0), baseCursor);
    for (const event of old) events.delete(event.id);
    metaStore.put(snapshot, SNAPSHOT_KEY);
    if (snapshotCursor !== undefined) metaStore.put(snapshotCursor, "snapshot_cursor");
    await done(tx);
    const gone = new Set(old.map((e) => e.id));
    this.snapshot = snapshot;
    this.events = new Map(stored.filter((e) => !gone.has(e.id)).map((e) => [e.id, e]));
    this.meta.snapshot_cursor = snapshotCursor;
    this.meta.cursor = cursor;
    this.meta.log_id = log_id;
    this.recompute();
    return old.length;
  }

  // --- photos waiting to upload -------------------------------------------------------

  async queuePhoto(photo: QueuedPhoto): Promise<void> {
    const tx = this.db.transaction("photos", "readwrite");
    tx.objectStore("photos").put(photo);
    await done(tx);
    this.notify();
  }

  /** Mark a queued photo refused, unless it was discarded or marked meanwhile. */
  async refusePhoto(id: string, reason: string): Promise<void> {
    const tx = this.db.transaction("photos", "readwrite");
    const os = tx.objectStore("photos");
    const row = await req(os.get(id) as IDBRequest<QueuedPhoto | undefined>);
    if (row && row.refused === undefined) os.put({ ...row, refused: reason });
    await done(tx);
    this.notify();
  }

  /** Oldest first, so uploads land in the order they were taken. */
  async queuedPhotos(): Promise<QueuedPhoto[]> {
    const tx = this.db.transaction("photos", "readonly");
    const all = await req(tx.objectStore("photos").getAll() as IDBRequest<QueuedPhoto[]>);
    return all.sort((a, b) => a.created_at - b.created_at || (a.id < b.id ? -1 : 1));
  }

  async dropQueuedPhoto(id: string): Promise<void> {
    const tx = this.db.transaction("photos", "readwrite");
    tx.objectStore("photos").delete(id);
    await done(tx);
    this.notify();
  }

  /** Skip an event of a type this build does not know, exactly as `recompute` does, and warn once. */
  private static filterKnown(events: Iterable<ReplayEvent>): ReplayEvent[] {
    // A future build may write a type this one does not know (the PWA precaches its shell, so an
    // old build can pull events from a newer server). Skip those rather than throw: they stay
    // stored, unapplied, until a build that knows them opens the store (FR-OFF-14).
    const known: ReplayEvent[] = [];
    let skipped = 0;
    for (const event of events) {
      if (KNOWN_EVENT_TYPES.has(event.type)) known.push(event);
      else skipped++;
    }
    if (skipped > 0) console.warn(`recompute: skipped ${skipped} event(s) of a type this build does not know`);
    return known;
  }

  /**
   * New known events onto `state`, incrementally where that is safe, or by a full rebuild
   * otherwise. Called after the events are already stored (in IndexedDB and `this.events`).
   */
  private applyKnown(events: Iterable<ReplayEvent>): void {
    const known = Store.filterKnown(events);
    if (known.length === 0) return;
    if (!this.tryApply(known)) {
      this.recompute();
      return;
    }
    this.notify();
  }

  /**
   * Apply `events` on top of the current state, mutating fresh copies of only the entities they
   * touch, and advance `frontier`/`applied` to match. Returns false - having changed nothing - if
   * that would not give the same answer as a full rebuild, so the caller can fall back to one.
   *
   * Two things make incremental apply unsafe:
   *  - an id already in `applied`: not a new event but a replacement of one already folded in
   *    (the server's own copy of an event this device sent, arriving with a clamped time - see
   *    `receive`). Reapplying it would double its effect (a pool's checked_out count, say).
   *  - sorting at or before `frontier` (replayOrder): a pulled batch from another device often
   *    lands in the middle of history, and applying it on top would ignore that ordering.
   * Both are cheap to check up front; the batch itself is sorted once and applied in order, each
   * event narrowing the check for the next (the frontier only advances).
   *
   * `apply()` mutates some of an entity's fields in place rather than reassigning them (a note or
   * photo pushed onto its array, the `movement` an `event_corrected` corrects) - fine when the
   * entity was just built fresh, as `replay` always does, but not when it is one a caller may
   * still be holding from before this call. So the touched entity is deep-cloned, not shallow-
   * copied, before `apply` runs; the untouched rest of `state` is left exactly as it was.
   */
  private tryApply(events: ReplayEvent[]): boolean {
    const sorted = [...events].sort(replayOrder);
    const first = sorted[0];
    if (!first) return true;
    if (sorted.some((e) => this.applied.has(e.id))) return false;
    if (this.frontier && replayOrder(first, this.frontier) <= 0) return false;
    let state = this.state;
    let last = first;
    for (const event of sorted) {
      const entities = { ...state[event.entity_type] };
      const entity = structuredClone(entities[event.entity_id] ?? {});
      apply(entity, event);
      entities[event.entity_id] = entity;
      state = { ...state, [event.entity_type]: entities };
      this.applied.add(event.id);
      last = event;
    }
    this.state = state;
    this.frontier = last;
    return true;
  }

  private recompute(): void {
    const known = Store.filterKnown(this.known.filter((e) => !e.folded));
    this.state = replay(known, this.snapshot);
    this.applied = new Set(known.map((e) => e.id));
    this.frontier = known.reduce<ReplayEvent | undefined>(
      (max, e) => (!max || replayOrder(e, max) > 0 ? e : max),
      undefined,
    );
    this.notify();
  }

  private notify(): void {
    this.version++;
    for (const listener of this.listeners) listener();
  }
}
