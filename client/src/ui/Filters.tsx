import type { Filter } from "../lib/inventory";
import { categories, keepers, subLocations } from "../lib/inventory";
import type { Store } from "../lib/store";
import { HomeSelect } from "./HomeSelect";

interface Props {
  store: Store;
  filter: Filter;
  onChange: (f: Filter) => void;
}

/** Location, shelf, status, needs, retired. Folded away on a phone, in a row at a desk. */
export function FilterFields({ store, filter, onChange }: Props) {
  const state = store.state;
  const people = keepers(store);
  const set = (patch: Partial<Filter>) => onChange({ ...filter, ...patch });
  return (
    <>
      <div className="row">
        <label className="tight">
          <span>Location</span>
          <HomeSelect
            state={state}
            location_id={filter.location_id}
            user_id={filter.home_user_id}
            people={people}
            none="Any"
            onChange={(pick) =>
              set({
                location_id: pick.location_id ?? undefined,
                home_user_id: pick.user_id ?? undefined,
                sub_location: undefined,
              })
            }
          />
        </label>
        {!filter.home_user_id && (
          <label className="tight">
            <span>Shelf</span>
            <select
              value={filter.sub_location ?? ""}
              onChange={(e) => set({ sub_location: e.target.value || undefined })}
            >
              <option value="">Any</option>
              {subLocations(state, filter.location_id).map((s) => (
                <option key={s} value={s}>
                  {s}
                </option>
              ))}
            </select>
          </label>
        )}
      </div>
      <div className="row">
        {categories(state).length > 0 && (
          <label className="tight">
            <span>Category</span>
            <select
              value={filter.category_id ?? ""}
              onChange={(e) => set({ category_id: e.target.value || undefined })}
            >
              <option value="">Any</option>
              {categories(state).map((c) => (
                <option key={c.id} value={c.id}>
                  {c.name}
                </option>
              ))}
            </select>
          </label>
        )}
        <label className="tight">
          <span>Status</span>
          <select
            value={filter.status ?? ""}
            onChange={(e) => set({ status: (e.target.value || undefined) as Filter["status"] })}
          >
            <option value="">Any</option>
            <option value="in">In</option>
            <option value="out">Out</option>
            <option value="missing">Missing</option>
          </select>
        </label>
        <label className="tight">
          <span>Needs</span>
          <select
            value={filter.needs ?? ""}
            onChange={(e) => set({ needs: (e.target.value || undefined) as Filter["needs"] })}
          >
            <option value="">Any</option>
            <option value="code">QR code</option>
            <option value="location">Location</option>
            <option value="shelf">Shelf</option>
          </select>
        </label>
      </div>
      <label className="check">
        <input type="checkbox" checked={Boolean(filter.retired)} onChange={(e) => set({ retired: e.target.checked })} />
        <span>Show retired</span>
      </label>
    </>
  );
}

/** How many filters are set, Show retired included. */
export const activeFilters = (filter: Filter): number => Object.values(filter).filter(Boolean).length;

/** The phone's version: out of the way until it is wanted. */
export function Filters(props: Props) {
  const active = activeFilters(props.filter);
  return (
    <details className="filters">
      <summary>Filters{active > 0 && ` (${active})`}</summary>
      <FilterFields {...props} />
    </details>
  );
}
