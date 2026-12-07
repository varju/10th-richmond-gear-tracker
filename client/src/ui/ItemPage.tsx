import { useEffect, useState } from "react";
import {
  addUnit,
  deleteItem,
  editedFields,
  groupWith,
  type ItemInput,
  addUnits,
  MAX_NEW_UNITS,
  validUnitCount,
  makeGeneric,
  makePool,
  makeSingle,
  markMissing,
  mergeItem,
  moveUnit,
  retireItem,
  unmergeItem,
  unretireItem,
  updateItem,
  updateUnit,
} from "../lib/actions";
import { hasOpenConflict } from "../lib/conflicts";
import { foundFor, resolveFound } from "../lib/found";
import {
  aliases,
  categoriesOf,
  categoryNames,
  type Code,
  codesFor,
  descriptionOf,
  displayName,
  generics,
  hasGearOut,
  homeLabel,
  isPool,
  type Item,
  item,
  nameOf,
  nextNumber,
  numberOf,
  numberTaken,
  parentOf,
  poolCounts,
  poolLots,
  matching,
  search,
  takesUnits,
  unitsOf,
  poolBlockers,
  describeBlockers,
} from "../lib/inventory";
import { itemReservations } from "../lib/itemReservations";
import {
  backFromCleaning,
  sendHomeFromPool,
  checkInPool,
  checkInPoolFromAnyone,
  markPoolFound,
  markPoolMissing,
  writeOffPool,
  checkOutPool,
  correctCleaner,
  changeEvent,
  correctPoolCleaner,
  type HistoryEntry,
  recount,
  returnPlan,
} from "../lib/movement";
import { openRepairs, raiseTicket, type Repair, repairsFor, stateLabel } from "../lib/repairs";
import { type Log, useRecord } from "../lib/record";
import { cleanerKey, type Movement, type State } from "../lib/replay";
import { tidyName } from "../lib/calendar";
import { isOverdue } from "../lib/reports";
import { reservation, todayIso } from "../lib/reservations";
import { back, entryState, navigate, setEntryState, useRoute } from "../lib/router";
import { timeline, type TimelineEntry } from "../lib/timeline";
import type { Store } from "../lib/store";
import { localDate, localMinute } from "../lib/time";
import { guard, leave, useUnsaved } from "../lib/unsaved";
import { eventAsked, type Session, sessionEvent } from "../lib/session";
import { useShell } from "../shell";
import { useStore } from "../useStore";
import { BoughtOn, HomeFields, ItemFields, SEVERAL } from "./ItemFields";
import { boughtLabel, holdingLabel, plural, statusLabel, userName } from "./labels";
import { CleanerField } from "./CleanerField";
import { EventPicker, EventStrip } from "./EventChoice";
import { ConfirmButton } from "./ConfirmButton";
import { CONFIRM_MS, MOVED_MS, MoveActions, movedText, useFlash } from "./MoveActions";
import { leftFact, WeighActions, WeighFields } from "./Weighing";
import { weighing } from "../lib/weighing";
import { useKeyboardForm } from "./keyboardForm";
import { RichText } from "./RichText";
import { NoteLine, NoteList } from "./Notes";
import { Page } from "./Page";
import { Photos, useBlockFileDrop } from "./Photos";
import { datesLabel } from "./Reservations";
import { RouteLink } from "./RouteLink";

interface Props {
  store: Store;
  id: string;
}

/** The movement an item is out under when its event can be corrected here; null when it is in. */
function correctableMovement(it: Item | undefined): Movement | null {
  return it && it.status === "out" && it.movement ? it.movement : null;
}

/** One item: what it is, where it lives, who has it, and what has happened to it (FR-INV-09). */
export function ItemPage({ store, id }: Props) {
  useStore(store);
  const { now, api } = useShell();
  const route = useRoute();
  const openInEdit = route.query.get("edit") === "1";
  const changingEvent = route.query.has("change");
  const [editing, setEditing] = useState(openInEdit);
  useBlockFileDrop(editing);
  const [merging, setMerging] = useState(false);
  const [grouping, setGrouping] = useState(false);
  const [moving, setMoving] = useState(false);
  const [moved, confirm] = useFlash(MOVED_MS);
  const state = store.state;
  const it = item(state, id);
  const admin = store.admin;
  // The whole record when there is signal, this device's 90 days when there is
  // not (FR-INV-31). Asked for once here, drawn by both blocks below. A merged
  // duplicate's events belong to the survivor, so its ids come too.
  const record = useRecord(store, "item", aliases(state, id), api);

  const stale = changingEvent && Boolean(it) && !correctableMovement(it);
  useEffect(() => {
    if (stale) navigate(`/items/${id}`, true);
  }, [stale, id]);

  useEffect(() => {
    if (openInEdit) setEditing(true);
  }, [openInEdit]);

  if (!it) {
    return (
      <Page title="Not found" back="/">
        <p>No item with that id. It may not have synced to this device yet.</p>
      </Page>
    );
  }

  if (it.deleted) {
    // A record made in error, gone from every list (FR-INV-32). Its page stays
    // readable so an old reference still names it; its codes were released.
    return (
      <Page title="Item" back="/">
        <h2 className="item-title">
          {displayName(state, it)}
          <span className="badge">Deleted</span>
        </h2>
        <p className="notice" role="note">
          This item was deleted.
        </p>
      </Page>
    );
  }

  if (editing) {
    return (
      <EditItem
        store={store}
        id={id}
        retired={Boolean(it.retired)}
        it={it}
        initial={{
          name: it.name ?? "",
          description: it.description ?? "",
          home_location_id: it.home_location_id ?? null,
          home_user_id: it.home_user_id ?? null,
          sub_location: it.sub_location ?? "",
          purchase_date: it.purchase_date ?? "",
          category_ids: categoriesOf(state, it),
          empty_weight: it.empty_weight ?? null,
          capacity: it.capacity ?? null,
        }}
        onDone={() => {
          setEditing(false);
          // Drop ?edit=1 so a reload shows the item, not the form.
          if (openInEdit) navigate(`/items/${id}`, true);
        }}
      />
    );
  }

  if (moving) {
    return <MovePicker store={store} id={id} onDone={() => setMoving(false)} />;
  }

  if (merging) {
    return (
      <MergePicker
        store={store}
        id={id}
        onDone={(survivor) => {
          setMerging(false);
          if (survivor) navigate(`/items/${survivor}`, true);
        }}
      />
    );
  }

  if (grouping) {
    return <GroupPicker store={store} id={id} onDone={() => setGrouping(false)} />;
  }

  const codes = codesFor(state, id);
  const onItem = { entity_type: "item", entity_id: id };
  const open = openRepairs(state, id);
  const mergedFrom = aliases(state, id).slice(1);

  if (it.merged_into) {
    // A folded duplicate. Its record stays readable; the survivor does everything else (FR-INV-13).
    const survivor = item(state, it.merged_into);
    return (
      <Page
        title="Item"
        back="/"
        actions={
          admin ? (
            <button type="button" onClick={() => unmergeItem(store, id)}>
              Unmerge
            </button>
          ) : undefined
        }
      >
        <h2 className="item-title">
          {displayName(state, it)}
          <span className="badge">Merged</span>
        </h2>
        <p className="notice" role="note">
          Merged into{" "}
          <RouteLink to={`/items/${it.merged_into}`}>
            {survivor ? displayName(state, survivor) : "(unknown item)"}
          </RouteLink>
        </p>
        <HistorySection store={store} id={id} record={record} />
        <AuditLink store={store} id={id} />
      </Page>
    );
  }

  if (isPool(it)) {
    // A counted stack: owned, in, and out by holder, moved by count (FR-INV-34, FR-INV-36).
    return (
      <PoolPage
        store={store}
        id={id}
        it={it}
        codes={codes}
        onEdit={() => setEditing(true)}
        photos={<Photos store={store} on={onItem} />}
        record={record}
      />
    );
  }

  if (it.generic) {
    // A name several things share: no code, no movements, no missing (FR-INV-21).
    return (
      <GenericPage
        store={store}
        it={it}
        onEdit={() => setEditing(true)}
        photos={<Photos store={store} on={onItem} />}
      />
    );
  }

  if (changingEvent && correctableMovement(it)) {
    return (
      <Page title="Item" back={`/items/${id}`}>
        <h2 className="item-title">{displayName(state, it)}</h2>
        <ChangeOutEvent store={store} it={it} />
      </Page>
    );
  }

  const reserved = itemReservations(state, it, todayIso(now()));
  const unitParent = parentOf(state, it);

  return (
    <Page
      title="Item"
      back="/"
      actions={
        <>
          <EventStrip store={store} />
          <MoveActions
            store={store}
            it={it}
            showEvent
            onMoved={(kind, _to, cleaner) => confirm(`${movedText(kind, cleaner)} · ${displayName(state, it)}`)}
          />
          <button type="button" onClick={() => setEditing(true)}>
            Edit
          </button>
          <AddQrCode id={id} has={codes.length > 0} />
          {it.parent_id && !it.retired && (
            <button type="button" onClick={() => setMoving(true)}>
              Move to another generic…
            </button>
          )}
          {!it.generic && !it.parent_id && !it.retired && (
            <button type="button" onClick={() => setGrouping(true)}>
              Group with another item…
            </button>
          )}
          {!it.parent_id && <DuplicateButton id={id} />}
          {admin && !it.retired && it.status === "in" && (
            <button type="button" onClick={() => setMerging(true)}>
              This is a duplicate record…
            </button>
          )}
          {unitParent && takesUnits(unitParent) && !it.retired && (
            <AddAnotherUnit store={store} genericId={unitParent.id} />
          )}
        </>
      }
    >
      {/* At a desk, what it is on the left and what has happened to it on the right (NFR-USE-10). */}
      <div className="two-col">
        <div>
          {moved && (
            <p className="confirmed" role="status">
              {moved}
            </p>
          )}
          <h2 className="item-title">
            {displayName(state, it)}
            {it.retired && <span className="badge">Retired</span>}
            {it.missing && <span className="badge">Missing</span>}
          </h2>
          {it.status === "out" && !it.missing && (
            <p className="held">{holdingLabel(state, it, store.meta.user?.id, now())}</p>
          )}
          {it.missing && (
            <p className="notice" role="note">
              Missing. Scanning it or returning it clears this.
            </p>
          )}
          {hasOpenConflict(state, id) && (
            <p className="notice notice-row" role="note">
              <span>Two check-outs overlapped.</span>
              <RouteLink className="minor" to="/conflicts">
                Review
              </RouteLink>
            </p>
          )}
          {foundFor(state, id).map((r) => (
            <p key={r.id} className="notice found-notice" role="note">
              <span>Reported found · {r.note}</span>
              <button type="button" className="minor" onClick={() => resolveFound(store, r.id)}>
                Resolve
              </button>
            </p>
          ))}
          {open.length > 0 && (
            <p className="notice" role="note">
              Needs repair · {open[0]!.description}
            </p>
          )}
          <dl className="facts">
            <dt>Status</dt>
            <dd>{statusLabel(state, it) + (isOverdue(state, it, now()) ? " · Overdue" : "")}</dd>
            {it.status === "out" && it.movement?.cleaner && (
              <>
                <dt>At home with</dt>
                <dd>
                  <OutCleaner store={store} it={it} />
                </dd>
              </>
            )}
            {it.status === "out" && it.movement && (
              <>
                <dt>Event</dt>
                <dd>
                  <OutEvent store={store} it={it} />
                </dd>
              </>
            )}
            {reserved.length > 0 && (
              <>
                <dt>Events</dt>
                {/* One line per camp, each a tap away, so packing for it starts from here (FR-INV-37). */}
                {reserved.map((r) => (
                  <dd key={r.id}>
                    <RouteLink to={`/events/${r.id}`}>
                      {r.event} · {datesLabel(r)}
                    </RouteLink>
                  </dd>
                ))}
              </>
            )}
            {weighing(state, it) && (
              <>
                <dt>Left</dt>
                <dd>{leftFact(store, it)}</dd>
              </>
            )}
            <dt>Home</dt>
            <dd>{homeLabel(state, it) || "—"}</dd>
            {categoriesOf(state, it).length > 0 && (
              <>
                <dt>{categoriesOf(state, it).length > 1 ? "Categories" : "Category"}</dt>
                <dd>{categoryNames(state, it)}</dd>
              </>
            )}
            {it.parent_id && (
              <>
                <dt>One of</dt>
                <dd className="one-of">
                  <RouteLink to={`/items/${it.parent_id}`}>{parentOf(state, it)?.name ?? "(unknown item)"}</RouteLink>
                  {` · #${numberOf(it) || "?"}`}
                  {it.nickname ? ` · ${it.nickname}` : ""}
                </dd>
              </>
            )}
            <dt>Description</dt>
            <dd className="prose">
              <Description state={state} it={it} />
            </dd>
            {mergedFrom.length > 0 && (
              <>
                <dt>Merged from</dt>
                {/* One line each, so the record it came from is a tap away and an Admin can put it back. */}
                {mergedFrom.map((a) => (
                  <dd key={a} className="merged-line">
                    <RouteLink to={`/items/${a}`}>{nameOf(state, a)}</RouteLink>
                    {admin && (
                      <button type="button" className="minor" onClick={() => void unmergeItem(store, a)}>
                        Unmerge
                      </button>
                    )}
                  </dd>
                ))}
              </>
            )}
          </dl>
          <WeighActions store={store} it={it} />

          <details className="fold">
            <summary>
              <h3 className="section">Details</h3>
            </summary>
            <dl className="facts">
              <dt>Bought</dt>
              <dd>{boughtLabel(state, it) || "—"}</dd>
              <dt>QR codes</dt>
              <dd>{codes.length || "None"}</dd>
              <dt>Added</dt>
              <dd>{it.added_at ? localDate(it.added_at) : "—"}</dd>
              <dt>Modified</dt>
              <dd>{it.modified_at ? localDate(it.modified_at) : "—"}</dd>
            </dl>
          </details>

          <h3 className="section">Photos</h3>
          <Photos store={store} on={onItem} />
        </div>
        <div>
          <h3 className="section">Repairs</h3>
          <Repairs store={store} id={id} />

          <HistorySection store={store} id={id} record={record} />
          <AuditLink store={store} id={id} />
        </div>
      </div>
    </Page>
  );
}

/**
 * A cleaner's name with a Change name button (FR-OUT-50), offering the names used lately. `save` appends the
 * correction like a note edit (FR-OUT-16). `shown` is what is read before editing; it defaults to the name.
 */
function CleanerName({
  store,
  name,
  shown = name,
  save,
}: {
  store: Store;
  name: string;
  shown?: string;
  save: (next: string) => Promise<unknown>;
}) {
  const [draft, setDraft] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  useUnsaved(draft !== null && draft.trim() !== name);

  async function submit() {
    if (draft === null) return;
    setBusy(true);
    setError(null);
    try {
      if (draft.trim() !== name) await save(draft);
      setDraft(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not change the name");
    } finally {
      setBusy(false);
    }
  }

  if (draft === null) {
    return (
      <>
        <span>{shown}</span>{" "}
        <button type="button" className="minor" onClick={() => setDraft(name)}>
          Change name
        </button>
      </>
    );
  }
  return (
    <>
      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
      <CleanerField store={store} value={draft} onChange={setDraft} disabled={busy} />
      <div className="row">
        <button type="button" className="primary" disabled={busy || draft.trim() === ""} onClick={() => void submit()}>
          Save
        </button>
        <button type="button" onClick={() => setDraft(null)}>
          Cancel
        </button>
      </div>
    </>
  );
}

/** Who has the single item at home with someone (FR-OUT-46), put right from here (FR-OUT-50). */
function OutCleaner({ store, it }: { store: Store; it: Item }) {
  const m = it.movement as Movement;
  return (
    <CleanerName
      store={store}
      name={m.cleaner ?? ""}
      save={(next) => correctCleaner(store, it.id, m.cleaning_id ?? m.id, next)}
    />
  );
}

/**
 * The event the item is out under, put right from here (FR-OUT-41) with the event question's
 * choices. Appended like a note edit (FR-OUT-16). A move linked to a reservation relinks to the
 * reservation of the new name.
 */
function OutEvent({ store, it }: { store: Store; it: Item }) {
  const m = it.movement as Movement;
  const event = typeof m.event === "string" ? m.event : null;
  const linked = typeof m.reservation_id === "string" ? reservation(store.state, m.reservation_id) : undefined;

  if (typeof m.reservation_id === "string") {
    const id = m.reservation_id;
    return (
      <>
        <RouteLink to={`/events/${id}`}>{event ?? linked?.event ?? "Event"}</RouteLink>{" "}
        <button type="button" className="minor" onClick={() => guard(() => navigate(`/items/${it.id}?change=1`))}>
          Change event
        </button>
      </>
    );
  }
  return (
    <>
      {event ?? "None"}{" "}
      <button type="button" className="minor" onClick={() => guard(() => navigate(`/items/${it.id}?change=1`))}>
        Change event
      </button>
    </>
  );
}

/** The picker for the event the item is out under; it is open while the address has `change`. */
function ChangeOutEvent({ store, it }: { store: Store; it: Item }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const m = it.movement as Movement;
  const event = typeof m.event === "string" ? m.event : null;

  async function pick(name: string | undefined) {
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      if ((name ?? null) !== event) await changeEvent(store, it.id, name ?? null);
      if (new URLSearchParams(location.search).has("change")) back(`/items/${it.id}`);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not change the event");
      setBusy(false);
    }
  }

  return (
    <EventPicker
      store={store}
      label="Correct event"
      busy={busy}
      error={error}
      lastUsed={eventAsked(store.meta, store.now()) ? store.meta.session_event : undefined}
      hide={event}
      onPick={(name) => void pick(name)}
      onCancel={() => back(`/items/${it.id}`)}
    />
  );
}

/** A second code is usually a mistake (FR-TAG-21), so an item that has one asks first. */
function AddQrCode({ id, has }: { id: string; has: boolean }) {
  const to = `/scan?for=${id}`;
  if (!has) {
    return (
      <RouteLink className="" to={to}>
        Add QR code
      </RouteLink>
    );
  }
  return (
    <ConfirmButton label="Add QR code" confirmLabel="Already has a QR code. Add another?" onConfirm={() => leave(to)} />
  );
}

/** Opens New item filled from this one; nothing is saved until Save (FR-INV-55). */
function DuplicateButton({ id }: { id: string }) {
  return (
    <RouteLink className="" to={`/items/new?from=${id}`}>
      Duplicate…
    </RouteLink>
  );
}

/** Add another unit without going back to the generic (FR-INV-45). */
function AddAnotherUnit({ store, genericId }: { store: Store; genericId: string }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function add() {
    // The new page remounts this button, so a double tap's second tap is held by the new history entry.
    const at = entryState("unitAdded");
    if (busy || (typeof at === "number" && Date.now() - at < CONFIRM_MS)) return;
    setBusy(true);
    setError(null);
    try {
      const id = await addUnit(store, genericId);
      navigate(`/items/${id}`);
      setEntryState("unitAdded", Date.now());
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not add a unit");
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <button type="button" disabled={busy} onClick={() => guard(() => void add())}>
        Add another unit
      </button>
      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
    </>
  );
}

/**
 * Take a record made in error off every list, for good (FR-INV-32). Retire
 * (FR-INV-04) is the one for gear written off: that item stays under "show
 * retired". This one does not come back.
 *
 * An Admin's, and only an item with nothing out. A generic waits until its units have
 * gone, so nothing is left under a name that is not there. Two taps, because
 * there is no undo (NFR-USE-07).
 */
function DeleteItem({ store, it }: { store: Store; it: Item }) {
  const admin = store.admin;
  if (!admin || (it.generic && unitsOf(store.state, it.id).length > 0)) return null;
  if (hasGearOut(store.state, it)) return <p className="muted small">Cannot delete: return it first.</p>;
  if (isPool(it) && poolCounts(it).missing > 0)
    return <p className="muted small">Cannot delete: mark it found or write it off first.</p>;

  async function remove() {
    await deleteItem(store, it.id);
    back("/items");
  }

  return (
    <ConfirmButton label="Delete for good…" confirmLabel="Really delete? This cannot be undone" onConfirm={remove} />
  );
}

/**
 * Lost, not written off (FR-INV-19). One tap: the next scan or check-in clears it. Any
 * signed-in user, not just an Admin: gear goes astray weekly, unlike Delete and Retire.
 * It leaves Edit once marked so the badge shows straight away.
 */
function MarkMissing({ store, it, onDone }: { store: Store; it: Item; onDone: () => void }) {
  if (it.generic || isPool(it) || it.retired || it.missing) return null;

  async function mark() {
    await markMissing(store, it.id);
    onDone();
  }

  return (
    <button type="button" onClick={() => void mark()}>
      Mark missing
    </button>
  );
}

/**
 * A generic with no units, or only unused ones, becomes a counted stack (FR-INV-40). Two taps: it cannot go back
 * (NFR-USE-07).
 */
function MakePool({ store, it, initial }: { store: Store; it: Item; initial: number }) {
  const [quantity, setQuantity] = useState(String(initial));
  const [error, setError] = useState<string | null>(null);
  const n = Number(quantity.trim());
  const valid = Number.isInteger(n) && n >= 1;

  async function convert() {
    try {
      const poolId = await makePool(store, it.id, n);
      navigate(`/items/${poolId}`, true);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not make it a counted stack");
    }
  }

  return (
    <>
      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
      <label className="tight">
        <span>How many</span>
        <input
          type="number"
          inputMode="numeric"
          min={1}
          step={1}
          value={quantity}
          onChange={(e) => setQuantity(e.target.value)}
        />
      </label>
      <ConfirmButton
        label="Make this a counted stack…"
        confirmLabel="Really make it a counted stack?"
        disabled={!valid}
        onConfirm={convert}
        resetKey={quantity}
      />
    </>
  );
}

/** "Checked out by Alice for Spring camp · 2026-09-01". */
export function describeMovement(state: State, e: HistoryEntry): string {
  const who = userName(state, e.actor_id);
  const when = localMinute(e.at);
  // A pool's lines carry a count instead of the whole item (FR-INV-34, FR-INV-35).
  if (e.type === "recounted") return `Recounted to ${e.count} by ${who}${e.reason ? `: ${e.reason}` : ""} · ${when}`;
  if (e.type === "pool_missing") {
    const from = e.holder_id && e.holder_id !== e.actor_id ? ` from ${userName(state, e.holder_id)}` : "";
    return `Marked ${e.count} missing${from} by ${who} · ${when}`;
  }
  if (e.type === "pool_written_off")
    return `Wrote off ${e.count} by ${who}${e.reason ? `: ${e.reason}` : ""} · ${when}`;
  if (e.type === "pool_found") return `Found ${e.count} by ${who} · ${when}`;
  if (e.type === "cleaning_ended") {
    return `Back from ${e.cleaner ? e.cleaner : "home"}${e.count != null ? ` · ${e.count}` : ""} by ${who} · ${when}`;
  }
  if (e.type === "cleaning_started") {
    return e.count != null
      ? `Sent home ${e.count} with ${e.cleaner} by ${who} · ${when}`
      : `Sent home with ${e.cleaner} by ${who} · ${when}`;
  }
  if (e.count != null) {
    if (e.type === "checked_in") {
      return `Returned ${e.count}${e.cleaner ? ` from ${e.cleaner}` : ""} by ${who} · ${when}`;
    }
    if (e.cleaner)
      return `Sent home ${e.count} with ${e.cleaner} by ${who}${e.event ? ` for ${e.event}` : ""} · ${when}`;
    return e.event
      ? `Checked out ${e.count} by ${who} for ${e.event} · ${when}`
      : `Checked out ${e.count} by ${who} · ${when}`;
  }
  if (e.type === "checked_in") return `Returned by ${who} · ${when}`;
  const forEvent = e.event ? ` for ${e.event}` : "";
  if (e.cleaner && !e.supersedes) return `Sent home with ${e.cleaner} by ${who}${forEvent} · ${when}`;
  if (e.supersedes) {
    // A transfer to another member names them, and who handed it over (FR-OUT-26).
    const handed = e.holder_id !== null && e.holder_id !== e.actor_id;
    const to = handed ? `${userName(state, e.holder_id)} by ${who}` : who;
    return `Transferred to ${to}${forEvent} · ${when}`;
  }
  return `Checked out by ${who}${forEvent} · ${when}`;
}

/** Every ticket the item has had, open ones first; closed ones stay (FR-REP-04). */
function Repairs({ store, id }: Props) {
  const tickets = repairsFor(store.state, id);
  return (
    <>
      {tickets.length > 0 && (
        <ul className="items">
          {tickets.map((r) => (
            <li key={r.id}>
              <RouteLink className="item" to={`/repairs/${r.id}`}>
                <span className="item-name">{describeRepair(r)}</span>
              </RouteLink>
            </li>
          ))}
        </ul>
      )}
      <ReportFault store={store} id={id} />
    </>
  );
}

/** A unit with none of its own shows its generic's, marked as such (FR-INV-82). */
function Description({ state, it }: { state: State; it: Item }) {
  const desc = descriptionOf(state, it);
  if (!desc) return "—";
  return (
    <>
      <RichText text={desc.text} />
      {desc.generic && <p className="muted">From {displayName(state, desc.generic)}</p>}
    </>
  );
}

/** "Open · zipper broken · 2026-09-01". */
export function describeRepair(r: Repair): string {
  return [stateLabel(r.state), r.description, r.added_at ? localDate(r.added_at) : ""].filter(Boolean).join(" · ");
}

/** Any signed-in user, a description, nothing else (FR-REP-01, FR-REP-02). */
function ReportFault({ store, id }: Props) {
  const [draft, setDraft] = useState<string | null>(null);
  const text = draft?.trim() ?? "";
  useUnsaved(text !== "", { save: commit });

  async function commit(): Promise<boolean> {
    if (text) await raiseTicket(store, id, text);
    setDraft(null);
    return true;
  }

  if (draft === null) {
    return (
      <button type="button" className="minor" onClick={() => setDraft("")}>
        Report a problem
      </button>
    );
  }
  return (
    <form
      className="note-edit"
      onSubmit={(e) => {
        e.preventDefault();
        void commit();
      }}
    >
      <textarea
        aria-label="Problem"
        autoFocus
        rows={2}
        placeholder="e.g. zipper broken on the bag"
        value={draft}
        onChange={(e) => setDraft(e.target.value)}
      />
      <button type="submit" className="minor primary" disabled={text === ""}>
        Save
      </button>
      <button type="button" className="minor" onClick={() => setDraft(null)}>
        Cancel
      </button>
    </form>
  );
}

/**
 * Movements and notes in one list, newest first. A note made on a movement sits
 * under it. `entries` come from the caller so a folded section computes the
 * timeline once, for its count and its rows both.
 */
function History({ store, id, entries }: { store: Store; id: string; entries: TimelineEntry[] }) {
  const on = { entity_type: "item", entity_id: id };
  return entries.length === 0 ? (
    <p className="muted">Nothing yet.</p>
  ) : (
    <ol className="history">
      {entries.map((e) =>
        e.kind === "movement" ? (
          <li key={e.id}>
            <span>{describeMovement(store.state, e.movement)}</span>
            <NoteList store={store} on={on} notes={e.movement.notes} />
          </li>
        ) : (
          <NoteLine key={e.id} store={store} on={on} note={e.note} />
        ),
      )}
    </ol>
  );
}

/**
 * History, folded behind its count: closed by default, on a phone and at a
 * desk alike, so the facts a person came for are not buried under a log
 * (NFR-USE-10). `record` is the server's whole answer, or null when this
 * device is on its own; either way the rows are drawn the same (FR-INV-31).
 */
function HistorySection({ store, id, record }: Props & { record: Log | null }) {
  const entries = timeline(record ?? store, id);
  return (
    <details className="fold">
      <summary>
        <h3 className="section">History · {entries.length}</h3>
      </summary>
      <History store={store} id={id} entries={entries} />
      <Reach record={record} />
    </details>
  );
}

/** The item's whole record, edits included (FR-USR-09). Admins only, like the log itself. */
function AuditLink({ store, id }: { store: Store; id: string }) {
  if (!store.admin) return null;
  return (
    <div>
      <RouteLink to={`/settings/audit?item=${encodeURIComponent(id)}`}>Open in audit log</RouteLink>
    </div>
  );
}

/** How far back the list goes. Nothing to say when it is the whole record (FR-INV-31). */
function Reach({ record }: { record: Log | null }) {
  if (record) return null;
  return <p className="muted small">Offline: what this device knows, the last 90 days.</p>;
}

/**
 * Pick the record this one doubles, then confirm (FR-INV-13). One thing, entered
 * twice: the duplicate points at the survivor and drops off the list. Two of the
 * same gear that both exist are a group, not a merge (FR-INV-30). The list is the
 * normal search, less this item; merged and retired items are already out of it.
 */
function MergePicker({ store, id, onDone }: { store: Store; id: string; onDone: (survivor?: string) => void }) {
  const [query, setQuery] = useState("");
  const [chosen, setChosen] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const state = store.state;
  const me = item(state, id);
  const survivor = chosen ? item(state, chosen) : undefined;
  // Nothing listed until a search: a long list buries the question above the search box.
  const candidates = query.trim() ? search(state, { query }).filter((c) => c.id !== id) : [];
  const myName = me ? displayName(state, me) : "";

  async function merge() {
    if (!chosen) return;
    try {
      await mergeItem(store, id, chosen);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not merge");
      return;
    }
    onDone(chosen);
  }

  if (survivor) {
    return (
      <Page
        title="Merge"
        actions={
          <>
            <button type="button" className="warn" onClick={merge}>
              Merge
            </button>
            <button type="button" onClick={() => setChosen(null)}>
              Cancel
            </button>
          </>
        }
      >
        {error && (
          <p className="error" role="alert">
            {error}
          </p>
        )}
        <p>
          Merge {myName} into {displayName(state, survivor)}?
        </p>
        <p className="muted">
          {myName} disappears from the list. Its stickers, movements and tickets go with {displayName(state, survivor)}.
          This can be undone from either page.
        </p>
      </Page>
    );
  }

  return (
    <Page
      title="Duplicate record"
      actions={
        <>
          <label className="tight">
            <span>Search</span>
            <input
              type="search"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              autoComplete="off"
              autoFocus
            />
          </label>
          <button type="button" onClick={() => onDone()}>
            Cancel
          </button>
        </>
      }
    >
      <p className="muted">
        Which item is {myName} a second record of? Pick the same physical thing, entered twice. For two of the same gear
        that both exist, go back and use “Group with another item…”.
      </p>
      <ul className="items">
        {candidates.map((c) => (
          <li key={c.id}>
            <button className="item" type="button" onClick={() => setChosen(c.id)}>
              <span className="item-name">{displayName(state, c)}</span>
              <span className="muted small">{homeLabel(state, c)}</span>
            </button>
          </li>
        ))}
      </ul>
    </Page>
  );
}

/**
 * Two of the same thing, each entered as its own item (FR-INV-30). Pick the
 * other one and both become units of one generic: a single item lends its name
 * to a new generic, a generic or one of its units is joined as it stands. Both
 * keep their own home, code, movements and tickets. Not a merge (FR-INV-13):
 * nothing here is a second record of one thing.
 */
function GroupPicker({ store, id, onDone }: { store: Store; id: string; onDone: () => void }) {
  const state = store.state;
  const [query, setQuery] = useState("");
  const [chosen, setChosen] = useState<string | null>(null);
  const [mine, setMine] = useState("2");
  const [theirs, setTheirs] = useState("1");
  const [error, setError] = useState<string | null>(null);
  const me = item(state, id);
  const myName = me ? displayName(state, me) : "";
  const other = chosen ? item(state, chosen) : undefined;
  const words = query.trim().toLowerCase();
  // Generics are not in search: they are a name, not a thing that moves. Both are offered here.
  const candidates = words
    ? matching(
        state,
        [
          ...generics(state).filter(takesUnits),
          ...search(state, { query }).filter((c) => {
            const parent = parentOf(state, c);
            return c.id !== id && (!parent || takesUnits(parent));
          }),
        ],
        query,
      )
    : [];

  function choose(otherId: string) {
    const picked = item(state, otherId);
    const generic = picked?.generic ? picked.id : picked?.parent_id;
    setTheirs("1");
    setMine(generic ? nextNumber(state, generic) : "2");
    setChosen(otherId);
  }

  async function group() {
    if (!chosen) return;
    try {
      await groupWith(store, id, chosen, { mine, other: theirs });
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not group them");
      return;
    }
    onDone();
  }

  if (other) {
    // A single item lends its name to a new generic, so it needs a number too.
    const fresh = !other.generic && !other.parent_id;
    const parent = other.generic ? other : parentOf(state, other);
    const sharedName = fresh ? other.name ?? "" : parent?.name ?? "(unknown item)";
    return (
      <Page
        title="Group"
        actions={
          <>
            <button type="button" className="primary" onClick={() => void group()} disabled={mine.trim() === ""}>
              Group
            </button>
            <button type="button" onClick={() => setChosen(null)}>
              Cancel
            </button>
          </>
        }
      >
        {error && (
          <p className="error" role="alert">
            {error}
          </p>
        )}
        <p>
          {fresh
            ? `${sharedName} becomes a name for both, and each becomes one of them.`
            : `${myName} becomes one of ${sharedName}.`}
        </p>
        {fresh && (
          <label>
            <span>The other one’s number</span>
            <input value={theirs} autoComplete="off" onChange={(e) => setTheirs(e.target.value)} />
          </label>
        )}
        <label>
          <span>This one’s number</span>
          <input value={mine} autoFocus autoComplete="off" onChange={(e) => setMine(e.target.value)} />
        </label>
        <p className="muted">
          Both stay in the inventory. Each keeps its own home, its sticker, its movements and its tickets.
        </p>
      </Page>
    );
  }

  return (
    <Page
      title="Group with"
      actions={
        <>
          <label className="tight">
            <span>Search</span>
            <input
              type="search"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              autoComplete="off"
              autoFocus
            />
          </label>
          <button type="button" onClick={onDone}>
            Cancel
          </button>
        </>
      }
    >
      <p className="muted">
        Which item is another of the same gear as {myName}? Both are kept. To fold away a second record of one thing, go
        back and use “This is a duplicate record…”.
      </p>
      <ul className="items">
        {candidates.map((c) => (
          <li key={c.id}>
            <button className="item" type="button" onClick={() => choose(c.id)}>
              <span className="item-name">{displayName(state, c)}</span>
              <span className="muted small">
                {c.generic ? plural(unitsOf(state, c.id).length, "unit") : homeLabel(state, c)}
              </span>
            </button>
          </li>
        ))}
      </ul>
    </Page>
  );
}

/**
 * One form for all three shapes. A unit edits its number and nickname where an
 * item edits its name; a single item can be turned into a generic (FR-INV-26)
 * or a counted stack (FR-INV-34) here. A counted stack asks once first: it cannot go back (NFR-USE-07).
 */
function EditItem({
  store,
  id,
  it,
  initial,
  retired,
  onDone,
}: {
  store: Store;
  id: string;
  it: Item;
  initial: ItemInput;
  retired: boolean;
  onDone: () => void;
}) {
  const unit = Boolean(it.parent_id);
  const parent = parentOf(store.state, it);
  const [values, setValues] = useState(initial);
  const [original] = useState(initial);
  const [originalNumber] = useState(numberOf(it));
  const [originalNickname] = useState(it.nickname ?? "");
  const [wasRetired] = useState(retired);
  const [number, setNumber] = useState(numberOf(it));
  const [nickname, setNickname] = useState(it.nickname ?? "");
  const [nowRetired, setNowRetired] = useState(retired);
  const [several, setSeveral] = useState(false);
  // What this one becomes when it turns into several. Offered "1", because it is the first (FR-INV-26).
  const [firstNumber, setFirstNumber] = useState("1");
  const [kind, setKind] = useState<"units" | "pool">("units");
  const [quantity, setQuantity] = useState("1");
  const [totalText, setTotalText] = useState("1");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [weightsOk, setWeightsOk] = useState(true);
  const n = number.trim();
  const named = (values.name ?? "").trim() !== "";
  const numbered = n !== "" && !numberTaken(store.state, it.parent_id ?? "", n, id);
  // makePool refuses gear that is out or retired.
  const canCount = it.status === "in" && !it.retired;
  const asPool = several && kind === "pool" && canCount;
  const qty = Number(quantity.trim());
  const validQuantity = Number.isInteger(qty) && qty >= 1;
  const askedTotal = Number(totalText.trim());
  // A retired item makes no extra live units.
  const total = nowRetired ? 1 : askedTotal;
  const validTotal = nowRetired || (totalText.trim() !== "" && validUnitCount(askedTotal));
  const canSave =
    weightsOk &&
    (unit ? numbered : named && (!several || (asPool ? validQuantity : firstNumber.trim() !== "" && validTotal)));
  const needsConfirm = asPool || (several && total > 1);
  const edits = editedFields(original, values);
  const dirty =
    nowRetired !== wasRetired ||
    several ||
    (unit && (n !== originalNumber || nickname.trim() !== originalNickname.trim())) ||
    Object.keys(edits).length > 0;
  // Leaving must not make a counted stack or many units without the confirm.
  useUnsaved(dirty, { save: () => apply().then((target) => target !== null), canSave: canSave && !needsConfirm });

  /** The id it now lives under, or null when it could not be saved. */
  async function apply(): Promise<string | null> {
    setSaving(true);
    setError(null);
    try {
      let target = id;
      if (unit) {
        const unitEdits: { number?: string; nickname?: string | null } = {};
        if (n !== originalNumber) unitEdits.number = n;
        if (nickname.trim() !== originalNickname.trim()) unitEdits.nickname = nickname.trim() || null;
        if (Object.keys(unitEdits).length) await updateUnit(store, id, unitEdits);
      }
      await updateItem(store, id, unit ? withoutName(edits) : edits, original.category_ids);
      if (asPool) target = await makePool(store, id, qty);
      else if (several) {
        const genericId = await makeGeneric(store, id, firstNumber);
        if (total > 1) await addUnits(store, genericId, total - 1);
      }
      if (nowRetired !== wasRetired) await (nowRetired ? retireItem : unretireItem)(store, target);
      return target;
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not save it");
      return null;
    } finally {
      setSaving(false);
    }
  }

  async function save() {
    const target = await apply();
    if (target === null) return;
    onDone();
    if (target !== id) navigate(`/items/${target}`, true);
  }

  return (
    <Page
      title={unit ? "Edit unit" : it.generic ? "Edit generic" : "Edit item"}
      actions={
        <>
          {needsConfirm ? (
            <ConfirmButton
              className="primary"
              label="Save"
              confirmLabel={asPool ? "Really make it a counted stack?" : `Really make ${total} units?`}
              onConfirm={save}
              disabled={saving || !canSave}
              resetKey={[several, kind, canCount, quantity, total, firstNumber].join("|")}
            />
          ) : (
            <button className="primary" type="button" onClick={save} disabled={saving || !canSave}>
              Save
            </button>
          )}
          <button type="button" onClick={() => guard(onDone)}>
            Cancel
          </button>
        </>
      }
    >
      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
      {unit ? (
        <>
          <label>
            <span>Number</span>
            {/* Text, not a number field: the gear may be labelled "A" or "3b" (FR-INV-23). */}
            <input value={number} autoComplete="off" onChange={(e) => setNumber(e.target.value)} />
          </label>
          {n !== "" && !numbered && <p className="error">#{n} is already used here. Pick another.</p>}
          <label>
            <span>Nickname (optional)</span>
            <input value={nickname} onChange={(e) => setNickname(e.target.value)} autoComplete="off" />
          </label>
          <HomeFields
            store={store}
            home_location_id={values.home_location_id ?? null}
            home_user_id={values.home_user_id ?? null}
            sub_location={values.sub_location ?? ""}
            onChange={(patch) => setValues({ ...values, ...patch })}
          />
          <label>
            <span>Description</span>
            <textarea
              value={values.description ?? ""}
              onChange={(e) => setValues({ ...values, description: e.target.value })}
              rows={3}
              aria-describedby={parent?.description ? "description-hint" : undefined}
            />
          </label>
          {parent?.description && (
            <p id="description-hint" className="muted">
              Leave it empty to use the generic’s description.
            </p>
          )}
          <BoughtOn
            value={values.purchase_date}
            onChange={(purchase_date) => setValues({ ...values, purchase_date })}
            hint={parent?.purchase_date ? "Leave it empty to use the generic’s date." : undefined}
          />
        </>
      ) : (
        <ItemFields store={store} values={values} onChange={setValues} generic={it.generic || several} />
      )}
      {!it.pool && <WeighFields store={store} it={it} values={values} onChange={setValues} onValid={setWeightsOk} />}
      {!unit && !it.generic && (
        <>
          <label className="check">
            <input type="checkbox" checked={several} onChange={(e) => setSeveral(e.target.checked)} />
            <span>{SEVERAL}</span>
          </label>
          {several && (
            <div className="row">
              <label className="check">
                <input type="radio" name="several-kind" checked={!asPool} onChange={() => setKind("units")} />
                <span>Labelled one by one</span>
              </label>
              <label className="check">
                <input
                  type="radio"
                  name="several-kind"
                  checked={asPool}
                  disabled={!canCount}
                  onChange={() => setKind("pool")}
                />
                <span>A stack we count</span>
              </label>
            </div>
          )}
          {several && !canCount && (
            <p className="muted small">
              {it.retired ? "Bring it back from retired" : "Check it in"} to make it a stack we count.
            </p>
          )}
          {several && !asPool && (
            <>
              <label>
                <span>This one’s number</span>
                <input value={firstNumber} autoComplete="off" onChange={(e) => setFirstNumber(e.target.value)} />
              </label>
              {!nowRetired && (
                <label className="tight">
                  <span>How many in all</span>
                  <input
                    type="text"
                    inputMode="numeric"
                    value={totalText}
                    onChange={(e) => setTotalText(e.target.value)}
                  />
                </label>
              )}
              {!validTotal && (
                <p className="error" role="alert">
                  A whole number from 1 to {MAX_NEW_UNITS}.
                </p>
              )}
              <p className="notice" role="note">
                {(values.name ?? "").trim()} becomes a name for several, and this one becomes #
                {firstNumber.trim() || "?"} under it. Its code, movements and tickets stay where they are.
                {validTotal && total > 1 ? ` It adds ${total - 1} more, with the next numbers.` : ""}
              </p>
            </>
          )}
          {asPool && (
            <>
              <label className="tight">
                <span>How many</span>
                <input
                  type="number"
                  inputMode="numeric"
                  min={1}
                  step={1}
                  value={quantity}
                  onChange={(e) => setQuantity(e.target.value)}
                />
              </label>
              <p className="notice" role="note">
                {(values.name ?? "").trim()} becomes a stack of {validQuantity ? qty : "?"}, counted rather than
                labelled. Its code comes along, and this page points to the stack.
              </p>
            </>
          )}
        </>
      )}
      <label className="check">
        <input type="checkbox" checked={nowRetired} onChange={(e) => setNowRetired(e.target.checked)} />
        <span>Retired</span>
      </label>
      <p className="muted small">
        {it.generic
          ? "A generic can be retired once every unit is."
          : "A retired item keeps its record and its history, but drops off the list and cannot be checked out."}
      </p>
      {/* Everyday actions live in the footer; these two are rare, so they sit here instead. */}
      <MarkMissing store={store} it={it} onDone={onDone} />
      <DeleteItem store={store} it={it} />
    </Page>
  );
}

/** A unit has no name and no categories of its own: both are its generic's (FR-INV-22, FR-SET-07). */
function withoutName(values: Partial<ItemInput>): Partial<ItemInput> {
  const { name, category_ids, ...rest } = values;
  return rest;
}

/**
 * A counted stack (FR-INV-34): owned, in, missing, and out by holder, checked out and
 * returned by count, recounted, optionally with a reason. No units, and neither "Group
 * with" nor "Make this a single item": a pool is not a name for units. It may
 * still carry a code, bound to the container that holds the stack (FR-TAG-15).
 */
function PoolPage({
  store,
  id,
  it,
  codes,
  onEdit,
  photos,
  record,
}: Props & {
  it: Item;
  codes: Code[];
  onEdit: () => void;
  photos: React.ReactNode;
  record: Log | null;
}) {
  const state = store.state;
  const [moved, confirm] = useFlash(MOVED_MS);
  const counts = poolCounts(it);
  const open = openRepairs(state, id);

  return (
    <Page
      title="Item"
      back="/"
      actions={
        <>
          <EventStrip store={store} />
          <PoolActions store={store} it={it} onMoved={confirm} />
          <button type="button" onClick={onEdit}>
            Edit
          </button>
          <AddQrCode id={id} has={codes.length > 0} />
          <DuplicateButton id={id} />
        </>
      }
    >
      {moved && (
        <p className="confirmed" role="status">
          {moved}
        </p>
      )}
      <h2 className="item-title">
        {it.name}
        <span className="badge">Counted stack</span>
        {it.retired && <span className="badge">Retired</span>}
      </h2>
      {open.length > 0 && (
        <p className="notice" role="note">
          Needs repair · {open[0]!.description}
        </p>
      )}
      <dl className="facts">
        <dt>Owned</dt>
        <dd>{counts.owned}</dd>
        <dt>In</dt>
        <dd>{counts.in}</dd>
        <dt>Out</dt>
        <dd>
          {counts.out.length === 0
            ? "None"
            : counts.out.map((o) => `${userName(state, o.holder_id)} · ${o.count}`).join(", ")}
        </dd>
        {counts.missing > 0 && (
          <>
            <dt>Missing</dt>
            <dd>{counts.missing}</dd>
          </>
        )}
        {cleaningShares(it).length > 0 && (
          <>
            <dt>At home with</dt>
            <dd>
              {cleaningShares(it).map((x) => (
                <div key={x.cleaner} className="cleaning-share">
                  <CleanerName
                    store={store}
                    name={x.cleaner}
                    shown={`${x.cleaner} · ${x.count}`}
                    save={(next) => correctPoolCleaner(store, it.id, x.cleaner, next)}
                  />
                </div>
              ))}
            </dd>
          </>
        )}
        <dt>Home</dt>
        <dd>{homeLabel(state, it) || "—"}</dd>
        {categoriesOf(state, it).length > 0 && (
          <>
            <dt>{categoriesOf(state, it).length > 1 ? "Categories" : "Category"}</dt>
            <dd>{categoryNames(state, it)}</dd>
          </>
        )}
        <dt>Description</dt>
        <dd className="prose">{it.description ? <RichText text={it.description} /> : "—"}</dd>
      </dl>

      <details className="fold">
        <summary>
          <h3 className="section">Details</h3>
        </summary>
        <dl className="facts">
          <dt>Bought</dt>
          <dd>{boughtLabel(state, it) || "—"}</dd>
          <dt>QR codes</dt>
          <dd>{codes.length || "None"}</dd>
          <dt>Added</dt>
          <dd>{it.added_at ? localDate(it.added_at) : "—"}</dd>
          <dt>Modified</dt>
          <dd>{it.modified_at ? localDate(it.modified_at) : "—"}</dd>
        </dl>
      </details>

      <h3 className="section">Repairs</h3>
      <Repairs store={store} id={id} />

      <h3 className="section">Photos</h3>
      {photos}

      <HistorySection store={store} id={id} record={record} />
      <AuditLink store={store} id={id} />
    </Page>
  );
}

/** A holder's pool count by where it came from: sent home with a cleaner, or not (FR-OUT-47). Ordinary first. */
function returnShares(it: Item, holderId: string | null) {
  const held = poolLots(it).find((o) => o.holder_id === holderId);
  if (!held) return [];
  const shares = new Map<string, { key: string; cleaner?: string; count: number }>();
  let ordinary = held.unknown;
  for (const lot of held.lots) {
    if (!lot.cleaner) {
      ordinary += lot.count;
      continue;
    }
    const key = cleanerKey(lot.cleaner);
    const found = shares.get(key);
    if (found) found.count += lot.count;
    else shares.set(key, { key, cleaner: tidyName(lot.cleaner), count: lot.count });
  }
  const cleaning = [...shares.values()];
  if (cleaning.length === 0) return [];
  return ordinary > 0 ? [{ key: "", count: ordinary }, ...cleaning] : cleaning;
}

/** Each Scouter's share of the pool at someone's home, by person (FR-OUT-51). */
function cleaningLots(it: Item) {
  const found: { holder_id: string; key: string; cleaner: string; count: number }[] = [];
  for (const held of poolLots(it)) {
    for (const lot of held.lots) {
      if (!lot.cleaner) continue;
      const key = cleanerKey(lot.cleaner);
      const share = found.find((x) => x.holder_id === held.holder_id && x.key === key);
      if (share) share.count += lot.count;
      else found.push({ holder_id: held.holder_id, key, cleaner: tidyName(lot.cleaner), count: lot.count });
    }
  }
  return found;
}

/** Who has some of the pool at home to clean, with how many, across every holder (FR-OUT-46). */
function cleaningShares(it: Item) {
  const found = new Map<string, { cleaner: string; count: number }>();
  for (const held of poolLots(it)) {
    for (const lot of held.lots) {
      if (!lot.cleaner) continue;
      const key = cleanerKey(lot.cleaner);
      const share = found.get(key);
      if (share) share.count += lot.count;
      else found.set(key, { cleaner: tidyName(lot.cleaner), count: lot.count });
    }
  }
  return [...found.values()];
}

type PoolMode = "out" | "in" | "recount" | "home" | "back" | "missing" | "found" | "writeoff";

/**
 * Check out, return, recount, and mark missing or found a pool, by count (FR-OUT-22, FR-OUT-23,
 * FR-INV-35, FR-INV-46, FR-INV-47). More than are in is refused, offering a recount first (FR-OUT-55). A check-out asks
 * the session's event first, as any check-out does (FR-OUT-05), unless
 * `session` is a reservation's packing session (FR-RES-03).
 */
export function PoolActions({
  store,
  it,
  session,
  onMoved,
  children,
}: {
  store: Store;
  it: Item;
  session?: Session;
  /** What was done, and which way it went: a scan during a packing session grows the reservation on "out". */
  onMoved: (message: string, kind: "out" | "in" | "recount" | "back" | "missing" | "found" | "writeoff") => void;
  children?: React.ReactNode;
}) {
  const [mode, setMode] = useState<PoolMode | null>(null);
  const [count, setCount] = useState("1");
  // Who is taking the stack home with someone (FR-OUT-46), and, on a return, whose share comes back (FR-OUT-47).
  const [cleaner, setCleaner] = useState("");
  const [from, setFrom] = useState("");
  const [holder, setHolder] = useState<string | null>(null);
  const [reason, setReason] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // The count a refused check-out was after; a recount then returns to it.
  const [resume, setResume] = useState<number | null>(null);
  const state = store.state;
  const me = store.meta.user?.id;
  // Read when the move is made (FR-OUT-05): before the event is answered, a check-out waits for it.
  const recorded = () => session ?? sessionEvent(store.meta, store.now());
  const { event, waits } = mode === "out" ? recorded() : {};
  const counts = poolCounts(it);
  const mine = counts.out.find((o) => o.holder_id === me)?.count ?? 0;
  const totalOut = counts.out.reduce((n, o) => n + o.count, 0);
  // Who to return from is offered only when there is a real choice (FR-OUT-23): several people holding some, or
  // the signed-in person holding none of their own. Leaving it on Anyone needs no pick (FR-OUT-58).
  const needsHolderPick = counts.out.length > 1 || mine === 0;
  const holderCount = (id: string | null) => counts.out.find((o) => o.holder_id === id)?.count ?? 0;
  const shares = (id: string | null) => returnShares(it, id);
  // Which share a return comes off: the one picked, or the only one there is.
  const shareList = holder ? shares(holder) : [];
  const share = shareList.find((x) => x.key === from) ?? shareList[0];
  const shareCount = (id: string | null, key: string) => {
    const list = shares(id);
    return (list.find((x) => x.key === key) ?? list[0])?.count ?? holderCount(id);
  };

  function open(next: PoolMode) {
    if (next !== "recount") setResume(null);
    setMode(next);
    setError(null);
    setReason("");
    setCleaner("");
    if (next === "in" && needsHolderPick) {
      setHolder(null);
      setFrom("");
      setCount(String(anyoneDefault()));
    } else if (next === "in" || next === "missing") {
      const def = mine > 0 ? me ?? null : counts.out[0]?.holder_id ?? me ?? null;
      setHolder(def);
      setFrom(shares(def)[0]?.key ?? "");
      setCount(next === "missing" ? "1" : String(shareCount(def, shares(def)[0]?.key ?? "") || 1));
    } else if (next === "back") {
      pickAtHome(`${atHome[0]?.holder_id}\0${atHome[0]?.key}`);
    } else {
      setHolder(null);
      setCount(next === "recount" ? String(Math.max(0, counts.in)) : "1");
    }
  }

  // Not what is at someone's home: yours first, else everyone's (FR-OUT-59).
  const anyoneDefault = () => {
    const home = (own: boolean) =>
      atHome.filter((x) => !own || x.holder_id === me).reduce((total, x) => total + x.count, 0);
    return mine - home(true) || totalOut - home(false) || totalOut;
  };

  function recountFirst() {
    setResume(n);
    open("recount");
  }

  function pickHolder(id: string) {
    if (id === "") {
      setHolder(null);
      setFrom("");
      setCount(String(anyoneDefault()));
      return;
    }
    setHolder(id);
    setFrom(shares(id)[0]?.key ?? "");
    setCount(mode === "missing" ? "1" : String(shareCount(id, shares(id)[0]?.key ?? "") || 1));
  }

  // Gear at someone's home, by who sent it (FR-OUT-51).
  const atHome = cleaningLots(it);
  function pickAtHome(value: string) {
    const [id = "", key = ""] = value.split("\0");
    setHolder(id);
    setFrom(key);
    setCount(String(atHome.find((x) => x.holder_id === id && x.key === key)?.count ?? 1));
  }
  const homeShare = atHome.find((x) => x.holder_id === holder && x.key === from);

  function pickShare(key: string) {
    setFrom(key);
    if (mode !== "missing") setCount(String(shareCount(holder, key) || 1));
  }

  const n = count.trim() === "" ? NaN : Number(count.trim());
  const valid = (amount: number) => Number.isInteger(amount) && (mode === "recount" ? amount >= 0 : amount >= 1);
  const validCount = valid(n);
  // What the signed-in Scouter has out that is not yet at someone's home (FR-OUT-46).
  const sendable = (poolLots(it).find((o) => o.holder_id === me)?.lots ?? [])
    .filter((l) => !l.cleaner)
    .reduce((total, l) => total + l.count, 0);
  const plan = mode === "in" && holder === null && validCount && n <= totalOut ? returnPlan(store, it, n) : [];
  const anyonePlan = plan.some((s) => s.holder_id !== me) ? plan : [];
  const overdraw = mode === "out" && validCount && n > counts.in;
  const overSend = mode === "home" && validCount && n > sendable;
  const needsName = mode === "home" && cleaner.trim() === "";

  async function submit(amount: number) {
    if (busy || !mode || !valid(amount) || needsName || overSend || (mode === "out" && amount > counts.in)) return;
    setBusy(true);
    setError(null);
    try {
      if (mode === "out") {
        const { event, reservation_id, waits } = recorded();
        await checkOutPool(store, it.id, {
          count: amount,
          event,
          reservation_id,
          waits,
          packing: session !== undefined,
        });
      } else if (mode === "home") {
        await sendHomeFromPool(store, it.id, { count: amount, cleaner });
      } else if (mode === "back") {
        await backFromCleaning(store, it.id, {
          cleaner: homeShare?.cleaner,
          count: amount,
          holder_id: homeShare?.holder_id,
        });
      } else if (mode === "in" && holder === null)
        await checkInPoolFromAnyone(store, it.id, { count: amount, packing: session !== undefined });
      else if (mode === "in")
        await checkInPool(store, it.id, {
          count: amount,
          holder_id: holder ?? undefined,
          cleaner: share?.cleaner,
          packing: session !== undefined,
        });
      else if (mode === "missing")
        await markPoolMissing(store, it.id, {
          count: amount,
          holder_id: holder ?? undefined,
          cleaner: share?.cleaner,
        });
      else if (mode === "found") await markPoolFound(store, it.id, amount);
      else if (mode === "writeoff") await writeOffPool(store, it.id, amount, reason);
      else await recount(store, it.id, amount, reason);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not record it");
      setBusy(false);
      return;
    }
    if (mode === "recount" && resume !== null) {
      const back = Math.min(resume, amount);
      setResume(null);
      setBusy(false);
      if (back < 1) {
        setMode(null);
        return;
      }
      open("out");
      setCount(String(back));
      return;
    }
    const label =
      mode === "out"
        ? `Checked out ${amount}`
        : mode === "home"
          ? `Sent home ${amount} to ${cleaner.trim()}`
          : mode === "back"
            ? `Back from ${homeShare?.cleaner ?? "home"} ${amount}`
            : mode === "in"
              ? `Returned ${amount}`
              : mode === "missing"
                ? `Marked ${amount} missing`
                : mode === "found"
                  ? `Found ${amount}`
                  : mode === "writeoff"
                    ? `Wrote off ${amount}`
                    : `Recounted to ${amount}`;
    setBusy(false);
    setMode(null);
    onMoved(`${label} · ${displayName(state, it)}`, mode === "home" ? "out" : mode);
  }

  if (it.retired) {
    return (
      <div className="move-actions">
        <p className="notice" role="note">
          Retired. Cannot be checked out.
        </p>
        {children}
      </div>
    );
  }

  return (
    <PoolForm className="move-actions" onSubmit={() => void submit(n)}>
      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
      {overSend && (
        <p className="error" role="alert">
          Only {sendable} out that could go home.
        </p>
      )}
      {overdraw && (
        <div className="row">
          <p className="notice" role="note">
            Only {Math.max(0, counts.in)} in. Are there more here?
          </p>
          <button type="button" disabled={busy} onClick={recountFirst}>
            Recount
          </button>
        </div>
      )}
      {(mode === "in" || mode === "missing") && needsHolderPick && (
        <label className="tight">
          <span>Who</span>
          <select value={holder ?? ""} onChange={(e) => pickHolder(e.target.value)}>
            {mode === "in" && <option value="">Anyone · {totalOut}</option>}
            {counts.out.map((o) => (
              <option key={o.holder_id} value={o.holder_id}>
                {userName(state, o.holder_id)} · {o.count}
              </option>
            ))}
          </select>
        </label>
      )}
      {(mode === "in" || mode === "missing") && shareList.length > 1 && (
        <label className="tight">
          <span>{mode === "missing" ? "Missing from" : "Returned from"}</span>
          <select value={share?.key ?? ""} onChange={(e) => pickShare(e.target.value)}>
            {shareList.map((x) => (
              <option key={x.key} value={x.key}>
                {x.cleaner ?? "Not sent home"} · {x.count}
              </option>
            ))}
          </select>
        </label>
      )}
      {mode === "back" && (
        <label className="tight">
          <span>Back from</span>
          <select value={`${holder}\0${from}`} onChange={(e) => pickAtHome(e.target.value)}>
            {atHome.map((x) => (
              <option key={`${x.holder_id}\0${x.key}`} value={`${x.holder_id}\0${x.key}`}>
                {x.cleaner} · {x.count}
                {x.holder_id !== me ? ` (${userName(state, x.holder_id)})` : ""}
              </option>
            ))}
          </select>
        </label>
      )}
      {mode === "home" && <CleanerField store={store} value={cleaner} onChange={setCleaner} disabled={busy} />}
      {mode && (
        <label className="tight">
          <span>How many</span>
          <input
            type="number"
            inputMode="numeric"
            min={mode === "recount" ? 0 : 1}
            max={
              mode === "in" && holder === null
                ? totalOut
                : mode === "in" || mode === "missing"
                  ? share?.count ?? holderCount(holder)
                  : mode === "back"
                    ? homeShare?.count
                    : mode === "found" || mode === "writeoff"
                      ? counts.missing
                      : undefined
            }
            step={1}
            autoFocus
            value={count}
            onChange={(e) => setCount(e.target.value)}
          />
        </label>
      )}
      {anyonePlan.length > 0 && (
        <p className="muted small">
          From {anyonePlan.map((s) => `${userName(state, s.holder_id)} ${s.count}`).join(", ")}
        </p>
      )}
      {(mode === "recount" || mode === "writeoff") && (
        <label>
          <span>Why (optional)</span>
          <textarea
            aria-label="Why (optional)"
            rows={2}
            placeholder={mode === "writeoff" ? "e.g. left at camp" : "e.g. counted on the shelf"}
            value={reason}
            onChange={(e) => setReason(e.target.value)}
          />
        </label>
      )}
      {mode === "out" && !waits && <p className="muted small event-hint">{event ? `Event: ${event}` : "No event"}</p>}
      {(mode === "out" ? counts.in : mode === "home" ? sendable : 0) > 1 && (
        <div className="row">
          <button type="button" disabled={busy} onClick={() => void submit(mode === "home" ? sendable : counts.in)}>
            All {mode === "home" ? sendable : counts.in}
          </button>
        </div>
      )}
      {mode ? (
        <div className="row" key="go">
          <button type="submit" className="primary" disabled={busy || !validCount || needsName || overSend || overdraw}>
            {mode === "out"
              ? "Check out"
              : mode === "home"
                ? "Send home"
                : mode === "back"
                  ? "Back from home"
                  : mode === "in"
                    ? "Return"
                    : mode === "missing"
                      ? "Mark missing"
                      : mode === "found"
                        ? "Found"
                        : mode === "writeoff"
                          ? "Write off"
                          : "Recount"}
          </button>
          <button
            type="button"
            onClick={() => {
              setMode(null);
              setResume(null);
            }}
          >
            Cancel
          </button>
        </div>
      ) : (
        <div className="row" key="pick">
          <button type="button" className="primary" onClick={() => open("out")}>
            Check out
          </button>
          {counts.out.length > 0 && (
            <button type="button" onClick={() => open("in")}>
              Return
            </button>
          )}
          <button type="button" onClick={() => open("recount")}>
            Recount
          </button>
          {counts.out.length > 0 && (
            <button type="button" onClick={() => open("missing")}>
              Mark missing
            </button>
          )}
          {counts.missing > 0 && (
            <button type="button" onClick={() => open("found")}>
              Found
            </button>
          )}
          {counts.missing > 0 && (
            <button type="button" onClick={() => open("writeoff")}>
              Write off
            </button>
          )}
          {atHome.length > 0 && (
            <button type="button" onClick={() => open("back")}>
              Back from home
            </button>
          )}
          {session === undefined && sendable > 0 && (
            <button type="button" className="minor" onClick={() => open("home")}>
              Send home with…
            </button>
          )}
        </div>
      )}
      {children}
    </PoolForm>
  );
}

/** The pool panel while a count is open: a tap off the number box closes the pad, and Return does what the button does. */
function PoolForm({
  onSubmit,
  className,
  children,
}: {
  onSubmit: () => void;
  className: string;
  children: React.ReactNode;
}) {
  const ref = useKeyboardForm();
  return (
    <form
      ref={ref}
      className={className}
      noValidate
      onSubmit={(e) => {
        e.preventDefault();
        onSubmit();
      }}
    >
      {children}
    </form>
  );
}

/**
 * A generic: the shared fields, its units and what each is doing, and one tap
 * to add another (FR-INV-21, FR-INV-22). No code, no movements, no missing.
 */
function GenericPage({
  store,
  it,
  onEdit,
  photos,
}: {
  store: Store;
  it: Item;
  onEdit: () => void;
  photos: React.ReactNode;
}) {
  const state = store.state;
  const [error, setError] = useState<string | null>(null);
  const units = unitsOf(state, it.id);
  const blockers = it.retired ? [] : poolBlockers(state, it.id, todayIso(store.now()));
  const live = units.filter((u) => !u.retired);
  // One unit to fall back to (FR-INV-33), not out from under someone (the
  // same guard mergeItem uses for its duplicate), or none at all (FR-INV-39).
  const canMakeSingle = !it.retired && (units.length === 0 || (units.length === 1 && units[0]!.status === "in"));

  async function add() {
    try {
      const id = await addUnit(store, it.id);
      navigate(`/items/${id}`);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not add a unit");
    }
  }

  async function makeItSingle() {
    try {
      const unitId = await makeSingle(store, it.id);
      navigate(`/items/${unitId}`, true);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not make it a single item");
    }
  }

  return (
    <Page
      title="Item"
      back="/"
      actions={
        <>
          {!it.retired && (
            <button className="primary" type="button" onClick={() => void add()}>
              Add a unit
            </button>
          )}
          <button type="button" onClick={onEdit}>
            Edit
          </button>
          <DuplicateButton id={it.id} />
          {canMakeSingle && (
            <button type="button" onClick={() => void makeItSingle()}>
              Make this a single item
            </button>
          )}
          {!it.retired &&
            (blockers.length === 0 ? (
              <MakePool key={units.length} store={store} it={it} initial={Math.max(units.length, 1)} />
            ) : (
              <p className="muted small">Cannot make a counted stack: {describeBlockers(blockers)}.</p>
            ))}
        </>
      }
    >
      <h2 className="item-title">
        {it.name}
        <span className="badge">Several</span>
        {it.retired && <span className="badge">Retired</span>}
      </h2>
      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
      <dl className="facts">
        <dt>Units</dt>
        <dd>{`${plural(live.length, "unit")} · ${live.filter((u) => u.status === "in" && !u.missing).length} in`}</dd>
        <dt>Default home</dt>
        <dd>{homeLabel(state, it) || "—"}</dd>
        {categoriesOf(state, it).length > 0 && (
          <>
            <dt>{categoriesOf(state, it).length > 1 ? "Categories" : "Category"}</dt>
            <dd>{categoryNames(state, it)}</dd>
          </>
        )}
        <dt>Description</dt>
        <dd className="prose">{it.description ? <RichText text={it.description} /> : "—"}</dd>
      </dl>

      <details className="fold">
        <summary>
          <h3 className="section">Details</h3>
        </summary>
        <dl className="facts">
          <dt>Bought</dt>
          <dd>{boughtLabel(state, it) || "—"}</dd>
          <dt>Added</dt>
          <dd>{it.added_at ? localDate(it.added_at) : "—"}</dd>
        </dl>
      </details>

      <h3 className="section">Units</h3>
      {units.length === 0 ? (
        <p className="muted">None yet. Add one, or scan a code and pick this one.</p>
      ) : (
        <ul className="items">
          {units.map((u) => (
            <li key={u.id}>
              <RouteLink className="item" to={`/items/${u.id}`}>
                <span>
                  <span className="item-name">{displayName(state, u)}</span>
                  {openRepairs(state, u.id).length > 0 && <span className="badge">Repair</span>}
                  {u.missing && <span className="badge">Missing</span>}
                  {u.retired && <span className="badge">Retired</span>}
                </span>
                <span className="muted small">{statusLabel(state, u)}</span>
              </RouteLink>
            </li>
          ))}
        </ul>
      )}

      <h3 className="section">Photos</h3>
      {photos}

      <AuditLink store={store} id={it.id} />
    </Page>
  );
}

/** File a unit under a different generic (FR-INV-28). Its history goes with it. */
function MovePicker({ store, id, onDone }: { store: Store; id: string; onDone: () => void }) {
  const state = store.state;
  const [error, setError] = useState<string | null>(null);
  const it = item(state, id);
  const choices = generics(state).filter((g) => takesUnits(g) && g.id !== it?.parent_id);

  async function move(parentId: string) {
    try {
      await moveUnit(store, id, parentId);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not move it");
      return;
    }
    onDone();
  }

  return (
    <Page
      title="Move to another generic"
      actions={
        <button type="button" onClick={onDone}>
          Cancel
        </button>
      }
    >
      <p className="muted">
        {it ? displayName(state, it) : ""} keeps its code, its movements and its tickets. A number already used under
        the new generic is bumped to the next free one.
      </p>
      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
      <ul className="items">
        {choices.map((g) => (
          <li key={g.id}>
            <button className="item" type="button" onClick={() => void move(g.id)}>
              <span className="item-name">{g.name}</span>
              <span className="muted small">{plural(unitsOf(state, g.id).length, "unit")}</span>
            </button>
          </li>
        ))}
        {choices.length === 0 && <li className="muted">No other generic to move it to.</li>}
      </ul>
    </Page>
  );
}
