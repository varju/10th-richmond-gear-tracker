import { useEffect, useState } from "react";
import { typeLabel } from "../lib/audit";
import { displayName, item as itemOf } from "../lib/inventory";
import type { State } from "../lib/replay";
import { refusedPhotos } from "../lib/photos";
import type { QueuedPhoto, Store } from "../lib/store";
import { localMinute } from "../lib/time";
import { useStore } from "../useStore";
import { Page } from "./Page";

/** The name of the thing a record was about, or a plain word where the store no longer knows it. */
function entityLabel(state: State, e: { entity_type: string; entity_id: string }): string {
  if (e.entity_type === "item") {
    const it = itemOf(state, e.entity_id);
    return it ? displayName(state, it) : "an item";
  }
  if (e.entity_type === "reservation")
    return (state.reservation?.[e.entity_id]?.event as string | undefined) ?? "an event";
  if (e.entity_type === "repair") return (state.repair?.[e.entity_id]?.description as string | undefined) ?? "a ticket";
  return "a record";
}

/** Photos the server refused, read again on every store change. */
export function useRefusedPhotos(store: Store): QueuedPhoto[] | undefined {
  const [photos, setPhotos] = useState<QueuedPhoto[]>();
  useEffect(() => {
    let cancelled = false;
    void refusedPhotos(store).then((p) => !cancelled && setPhotos(p));
    return () => {
      cancelled = true;
    };
    // oxlint-disable-next-line react-hooks/exhaustive-deps
  }, [store, store.version]);
  return photos;
}

/** A small picture of the photo, so two of one item can be told apart. */
function Thumb({ photo }: { photo: QueuedPhoto }) {
  const [url, setUrl] = useState<string>();
  useEffect(() => {
    const made = URL.createObjectURL(new Blob([photo.bytes], { type: photo.content_type }));
    setUrl(made);
    return () => URL.revokeObjectURL(made);
    // oxlint-disable-next-line react-hooks/exhaustive-deps
  }, [photo.id]);
  return url ? <img src={url} alt="" width={48} height={48} style={{ objectFit: "cover" }} /> : null;
}

/** What this device tried to record that the server would not take (docs/tasks.md, "Sync"). */
export function SettingsRefused({ store }: { store: Store }) {
  useStore(store);
  const refused = store.rejected;
  const photos = useRefusedPhotos(store);
  if (photos === undefined)
    return (
      <Page title="Refused records" back="/settings">
        {null}
      </Page>
    );

  return (
    <Page title="Refused records" back="/settings">
      <p className="muted small">Made on this device, but the server would not take them. Nothing else was affected.</p>
      {refused.length === 0 && photos.length === 0 ? (
        <p className="muted small">None.</p>
      ) : (
        <ul className="names" aria-label="Refused records">
          {refused.map((e) => (
            <li key={e.id} className="row">
              <span className="small">
                {typeLabel(e.type)} · {entityLabel(store.state, e)} · {localMinute(e.occurred_at)}
                <br />
                {e.reason}
              </span>
              <button type="button" className="minor" onClick={() => void store.discard(e.id)}>
                Discard
              </button>
            </li>
          ))}
          {photos.map((p) => (
            <li key={p.id} className="row">
              <Thumb photo={p} />
              <span className="small">
                Photo · {entityLabel(store.state, p)} · {localMinute(p.created_at)}
                <br />
                {p.refused}
              </span>
              <button type="button" className="minor" onClick={() => void store.dropQueuedPhoto(p.id)}>
                Discard
              </button>
            </li>
          ))}
        </ul>
      )}
    </Page>
  );
}
