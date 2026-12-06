import type { Store } from "../lib/store";
import { Page } from "./Page";
import { RouteLink } from "./RouteLink";
import { Search } from "./Search";

interface Props {
  store: Store;
}

/** The whole list on a phone, searched and filtered (FR-INV-07, FR-INV-25). The desk gets a table instead. */
export function Inventory({ store }: Props) {
  return (
    <Page
      title="Inventory"
      back="/"
      actions={
        <div className="row">
          <RouteLink className="primary" to="/scan">
            Scan
          </RouteLink>
          <RouteLink className="" to="/items/new">
            New item
          </RouteLink>
        </div>
      }
    >
      <Search store={store} path="/items" />
    </Page>
  );
}
