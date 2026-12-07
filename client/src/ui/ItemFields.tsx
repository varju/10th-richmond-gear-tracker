import { useState } from "react";
import type { RefObject } from "react";
import { categoryNameError, createCategory, type ItemInput } from "../lib/actions";
import { activeUsers, categories, subLocations } from "../lib/inventory";
import { HomeSelect } from "./HomeSelect";
import type { Store } from "../lib/store";

interface Props {
  store: Store;
  values: ItemInput;
  onChange: (values: ItemInput) => void;
  /** So a screen can put the cursor back on the name. */
  nameRef?: RefObject<HTMLInputElement | null>;
  /** A generic: its home is where new units start (FR-INV-29). */
  generic?: boolean;
}

export const EMPTY_ITEM: ItemInput = {
  name: "",
  description: "",
  home_location_id: null,
  sub_location: "",
  purchase_date: "",
  category_ids: [],
};

/** The tick that turns one item into a name several things share (FR-INV-21, FR-INV-26). */
export const SEVERAL = "We have several of these";

/** The purchase date box. `hint` says what empty means, for a unit. */
export function BoughtOn({
  value,
  onChange,
  hint,
}: {
  value?: string | null;
  onChange: (value: string) => void;
  hint?: string;
}) {
  return (
    <>
      <label>
        <span>Bought on</span>
        <input
          type="date"
          value={value ?? ""}
          onChange={(e) => onChange(e.target.value)}
          autoComplete="off"
          aria-describedby={hint ? "bought-on-hint" : undefined}
        />
      </label>
      {hint && (
        <p id="bought-on-hint" className="muted">
          {hint}
        </p>
      )}
    </>
  );
}

/** The fields of an item, for creating and editing. The parent owns the values and the Save button. */
export function ItemFields({ store, values, onChange, nameRef, generic }: Props) {
  const state = store.state;
  const set = (patch: Partial<ItemInput>) => onChange({ ...values, ...patch });
  const cats = categories(state);
  const [addingCategory, setAddingCategory] = useState(false);
  const [newCategoryName, setNewCategoryName] = useState("");
  const [categoryError, setCategoryError] = useState<string | null>(null);
  const tickedIds = values.category_ids ?? [];
  const tickedNames = cats.filter((c) => tickedIds.includes(c.id)).map((c) => c.name);

  /** Ticks an existing category of the same name (case-insensitive) rather than making a second one. */
  async function addCategory() {
    const name = newCategoryName.trim();
    if (!name) return;
    const existing = cats.find((c) => c.name.toLowerCase() === name.toLowerCase());
    const refused = existing ? null : categoryNameError(name);
    setCategoryError(refused);
    if (refused) return;
    const id = existing ? existing.id : await createCategory(store, name);
    const ids = values.category_ids ?? [];
    if (!ids.includes(id)) set({ category_ids: [...ids, id] });
    setNewCategoryName("");
    setAddingCategory(false);
  }

  return (
    <>
      <label>
        <span>Name</span>
        <input
          ref={nameRef}
          value={values.name ?? ""}
          onChange={(e) => set({ name: e.target.value })}
          required
          autoComplete="off"
        />
      </label>
      <HomeFields
        store={store}
        home_location_id={values.home_location_id ?? null}
        home_user_id={values.home_user_id ?? null}
        sub_location={values.sub_location ?? ""}
        onChange={set}
        label={generic ? "Default home" : "Home location"}
      />
      <details className="fold categories-fold">
        <summary>Categories · {tickedNames.length > 0 ? tickedNames.join(", ") : "None"}</summary>
        <fieldset className="categories" aria-label="Categories">
          {cats.map((c) => {
            const ids = values.category_ids ?? [];
            return (
              <label key={c.id} className="check">
                <input
                  type="checkbox"
                  checked={ids.includes(c.id)}
                  onChange={(e) =>
                    set({ category_ids: e.target.checked ? [...ids, c.id] : ids.filter((id) => id !== c.id) })
                  }
                />
                <span>{c.name}</span>
              </label>
            );
          })}
          {addingCategory ? (
            <div className="row">
              <input
                aria-label="New category"
                placeholder="New category"
                value={newCategoryName}
                onChange={(e) => {
                  setNewCategoryName(e.target.value);
                  setCategoryError(null);
                }}
                onKeyDown={(e) => e.key === "Enter" && (e.preventDefault(), void addCategory())}
                autoComplete="off"
                autoFocus
              />
              <button
                className="small"
                type="button"
                onClick={() => void addCategory()}
                disabled={!newCategoryName.trim()}
              >
                Add
              </button>
              <button
                className="small"
                type="button"
                onClick={() => {
                  setAddingCategory(false);
                  setNewCategoryName("");
                  setCategoryError(null);
                }}
              >
                Cancel
              </button>
              {categoryError && (
                <p className="error" role="alert">
                  {categoryError}
                </p>
              )}
            </div>
          ) : (
            <button className="small" type="button" onClick={() => setAddingCategory(true)}>
              New category…
            </button>
          )}
        </fieldset>
      </details>
      <label>
        <span>Description</span>
        <textarea value={values.description ?? ""} onChange={(e) => set({ description: e.target.value })} rows={3} />
      </label>
      <BoughtOn value={values.purchase_date} onChange={(purchase_date) => set({ purchase_date })} />
    </>
  );
}

interface HomeProps {
  store: Store;
  home_location_id: string | null;
  home_user_id?: string | null;
  sub_location: string;
  onChange: (patch: { home_location_id?: string | null; home_user_id?: string | null; sub_location?: string }) => void;
  /** "Home location", or "Default home" on a generic (FR-INV-29). */
  label?: string;
}

/**
 * Where a thing belongs: a location from the list and a free-text shelf (FR-INV-02, FR-SET-03), or a
 * person who keeps it (FR-INV-59). Picking one clears the other.
 */
export function HomeFields({
  store,
  home_location_id,
  home_user_id,
  sub_location,
  onChange,
  label = "Home location",
}: HomeProps) {
  const state = store.state;
  const suggestions = subLocations(state, home_location_id ?? undefined);
  return (
    <>
      <label>
        <span>{label}</span>
        <HomeSelect
          state={state}
          location_id={home_location_id}
          user_id={home_user_id}
          people={activeUsers(state)}
          none="None"
          onChange={(pick) =>
            onChange(
              pick.user_id
                ? { home_user_id: pick.user_id, home_location_id: null, sub_location: "" }
                : { home_location_id: pick.location_id, home_user_id: null },
            )
          }
        />
      </label>
      {!home_user_id && (
        <label>
          <span>Shelf</span>
          <input
            list="sub-locations"
            value={sub_location}
            onChange={(e) => onChange({ sub_location: e.target.value })}
            autoComplete="off"
          />
          <datalist id="sub-locations">
            {suggestions.map((s) => (
              <option key={s} value={s} />
            ))}
          </datalist>
        </label>
      )}
    </>
  );
}
