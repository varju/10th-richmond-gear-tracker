import { useState } from "react";
import { InUse } from "../lib/actions";
import { ConfirmButton } from "./ConfirmButton";
import { useUnsaved } from "../lib/unsaved";

interface Named {
  id: string;
  name: string;
}

interface Props {
  /** Singular, lower case: "location". */
  noun: string;
  items: Named[];
  onAdd: (name: string) => Promise<unknown>;
  onRename: (id: string, name: string) => Promise<unknown>;
  onDelete: (id: string) => Promise<unknown>;
  /** How many items lose this name when it is deleted. Above 0, Delete asks first. */
  inUse?: (id: string) => number;
  /** A reason the name is refused, shown instead of adding or renaming. */
  nameError?: (name: string) => string | null;
}

/** Locations and categories: a list of names to add to, rename, or delete (FR-SET-02, FR-SET-05, FR-SET-12). */
export function NameList({ noun, items, onAdd, onRename, onDelete, inUse, nameError }: Props) {
  const [adding, setAdding] = useState("");
  const [editing, setEditing] = useState<{ id: string; name: string } | null>(null);
  const [error, setError] = useState<string | null>(null);

  const using = new Map(items.map((n) => [n.id, inUse?.(n.id) ?? 0]));

  // A name typed but not added, or a rename not saved, is a draft; leaving asks first.
  const original = editing ? items.find((n) => n.id === editing.id)?.name : undefined;
  useUnsaved(adding.trim() !== "", { save: add, canSave: !nameError?.(adding) });
  useUnsaved(editing !== null && editing.name.trim() !== original, {
    save: rename,
    canSave: Boolean(editing?.name.trim()) && !nameError?.(editing?.name ?? ""),
  });

  async function remove(id: string) {
    setError(null);
    try {
      await onDelete(id);
    } catch (e) {
      if (e instanceof InUse) setError(`In use by ${e.names.join(", ")}. Move them first.`);
      else throw e;
    }
  }

  async function add(): Promise<boolean> {
    if (!adding.trim()) return true;
    const refused = nameError?.(adding);
    setError(refused ?? null);
    if (refused) return false;
    await onAdd(adding);
    setAdding("");
    return true;
  }

  async function rename(): Promise<boolean> {
    if (!editing || !editing.name.trim()) return true;
    const refused = nameError?.(editing.name);
    setError(refused ?? null);
    if (refused) return false;
    await onRename(editing.id, editing.name);
    setEditing(null);
    return true;
  }

  return (
    <>
      <ul className="names">
        {items.map((n) =>
          editing?.id === n.id ? (
            <li key={n.id} className="row">
              <input
                aria-label={`New name for ${n.name}`}
                value={editing.name}
                onChange={(e) => {
                  setEditing({ id: n.id, name: e.target.value });
                  setError(null);
                }}
                onKeyDown={(e) => e.key === "Enter" && (e.preventDefault(), void rename())}
                autoFocus
              />
              <button className="small" type="button" onClick={rename} aria-label={`Save ${n.name}`}>
                Save
              </button>
              <button
                className="small"
                type="button"
                onClick={() => {
                  setEditing(null);
                  setError(null);
                }}
              >
                Cancel
              </button>
            </li>
          ) : (
            <li key={n.id} className="row">
              <span className="name">{n.name}</span>
              <button
                className="small"
                type="button"
                onClick={() => {
                  setError(null);
                  setEditing({ id: n.id, name: n.name });
                }}
                aria-label={`Rename ${n.name}`}
              >
                Rename
              </button>
              {(using.get(n.id) ?? 0) > 0 ? (
                <ConfirmButton
                  className="small"
                  label="Delete"
                  confirmLabel={using.get(n.id) === 1 ? "Remove from 1 item?" : `Remove from ${using.get(n.id)} items?`}
                  ariaLabel={`Delete ${n.name}`}
                  confirmAriaLabel={`Really delete ${n.name}?`}
                  onConfirm={() => remove(n.id)}
                />
              ) : (
                <button className="small" type="button" onClick={() => remove(n.id)} aria-label={`Delete ${n.name}`}>
                  Delete
                </button>
              )}
            </li>
          ),
        )}
      </ul>
      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
      <div className="row">
        <input
          aria-label={`New ${noun}`}
          placeholder={`New ${noun}`}
          value={adding}
          onChange={(e) => {
            setAdding(e.target.value);
            setError(null);
          }}
          onKeyDown={(e) => e.key === "Enter" && (e.preventDefault(), void add())}
          autoComplete="off"
        />
        <button className="small" type="button" onClick={add} disabled={!adding.trim()}>
          Add
        </button>
      </div>
    </>
  );
}
