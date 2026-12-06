"""Reservation clashes: what a draft cannot share its dates with (FR-RES-05, FR-RES-15),
and what a draft alone asks for more of than we have (FR-RES-59).

This runs twice, here and in TypeScript on the device (client/src/lib/reservations.ts).
The shared vectors under vectors/reservations/ are the contract, the same
arrangement as replay. The assistant needs the answer in its reply (FR-MCP-06),
so a device is not the only place that can work it out.

Change a rule here, change a vector, and the other side fails until it catches up.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from gear_tracker import views
from gear_tracker.replay import State

Draft = dict[str, Any]
"""An event, its days, and what it needs: `event`, `starts`, `ends`, `items`, `generics`."""


def _owned(state: State, generic_id: str) -> int:
    """What we actually have of a generic: a pool's count owned (FR-INV-36), or unretired units."""
    generic = views.item(state, generic_id)
    if generic and views.is_pool(generic):
        return views.pool_counts(generic)["owned"]
    return sum(1 for unit in views.units_of(state, generic_id) if not unit.get("retired"))


def _generic_ids_of(state: State, draft: Draft) -> dict[str, None]:
    """Every generic id `draft` reserves, whether by count or by naming one of its units (FR-RES-15):
    a draft that only names a unit must still be capacity-checked, not just one that reserves by count.
    """
    ids = [line["item_id"] for line in draft.get("generics") or []]
    for i in views.named_items(state, draft):
        parent_id = (views.item(state, i) or {}).get("parent_id")
        if parent_id:
            ids.append(parent_id)
    return dict.fromkeys(ids)


def conflicts(state: State, draft: Draft, exclude_id: str | None = None) -> list[dict[str, str]]:
    """Other reservations this one cannot share the dates with. One entry each.

    An item named in both is a clash. A generic is a clash when everything
    reserved of it on any one day, by count or by name, is more than we have
    unretired units (FR-RES-15). Only reservations out on a day that is short
    are named, each with its own worst short day's count.
    """
    others = [r for r in views.reservations(state) if r["id"] != exclude_id and views.overlaps(r, draft)]
    found: dict[str, list[str]] = {}

    def add(other: Draft, detail: str) -> None:
        found.setdefault(other["id"], []).append(detail)

    for other in others:
        theirs = views.named_items(state, other)
        for item_id in views.named_items(state, draft):
            if item_id in theirs:
                add(other, views.name_of(state, item_id))

    # Named units count once each, however many reservations name them; naming the same tent
    # twice is the item clash above, not a count one. Demand only rises on a start day, so the
    # busiest day is the draft's first or another's first within it; every short day is one of them.
    days = sorted({draft["starts"], *(max(r["starts"], draft["starts"]) for r in others)})
    for generic_id in _generic_ids_of(state, draft):
        owned = _owned(state, generic_id)

        def by_count(r: Draft, generic_id: str = generic_id) -> int:
            return sum(line["quantity"] for line in r.get("generics") or [] if line["item_id"] == generic_id)

        def by_name(r: Draft, generic_id: str = generic_id) -> list[str]:
            return [
                i for i in views.named_items(state, r) if (views.item(state, i) or {}).get("parent_id") == generic_id
            ]

        worst: dict[str, int] = {}
        for day in days:
            on_day = [r for r in others if r["starts"] <= day <= r["ends"]]
            group = [draft, *on_day]
            named = {item_id for r in group for item_id in by_name(r)}
            total = len(named) + sum(by_count(r) for r in group)
            if total > owned:
                for r in on_day:
                    if by_count(r) > 0 or by_name(r):
                        worst[r["id"]] = max(worst.get(r["id"], 0), total)
        for other in others:
            if other["id"] in worst:
                add(other, f"{worst[other['id']]} × {views.name_of(state, generic_id)}, we have {owned}")

    by_id = {r["id"]: r for r in others}
    return [
        {"id": other_id, "event": by_id[other_id].get("event") or "", "detail": ", ".join(details)}
        for other_id, details in found.items()
    ]


def describe(clashes: list[dict[str, str]]) -> str:
    """The sentence the app shows when it refuses to save (FR-RES-05). The assistant says the same thing."""
    return "Already reserved for " + "; ".join(f"{c['event']} ({c['detail']})" for c in clashes) + "."


def _wanted(state: State, draft: Draft, named: list[str], generic_id: str) -> int:
    return sum(1 for i in named if (views.item(state, i) or {}).get("parent_id") == generic_id) + sum(
        line["quantity"] for line in draft.get("generics") or [] if line["item_id"] == generic_id
    )


def over_stock(state: State, draft: Draft, saved: Draft | None = None) -> list[dict[str, Any]]:
    """Each generic the draft alone asks for more of than we have, by count and by name (FR-RES-59).
    Editing a saved event, only a generic it asks more of than `saved` did counts.
    Twin of overStock in reservations.ts."""
    named = views.named_items(state, draft)
    saved_named = views.named_items(state, saved) if saved else []
    short = []
    for generic_id in _generic_ids_of(state, draft):
        owned = _owned(state, generic_id)
        wanted = _wanted(state, draft, named, generic_id)
        if wanted > owned and (saved is None or wanted > _wanted(state, saved, saved_named, generic_id)):
            short.append(
                {"item_id": generic_id, "name": views.name_of(state, generic_id), "wanted": wanted, "owned": owned}
            )
    return short


def describe_over_stock(short: list[dict[str, Any]]) -> str:
    """The sentence the app shows when a draft alone asks for more than we have (FR-RES-60)."""
    return "More than we have: " + "; ".join(f"{s['wanted']} × {s['name']}, we have {s['owned']}" for s in short) + "."


def _shift(iso: str, days: int) -> str:
    return (date.fromisoformat(iso) + timedelta(days=days)).isoformat()


def _near_window(r: Draft) -> Draft:
    """Seven days either side (FR-RES-19)."""
    return {"starts": _shift(r["starts"], -7), "ends": _shift(r["ends"], 7)}


def _short_dates(r: Draft) -> str:
    starts, ends = r.get("starts") or "", r.get("ends") or ""
    return starts if starts == ends else f"{starts} – {ends}"


def nearby(state: State, draft: Draft, exclude_id: str | None = None) -> dict[str, list[dict[str, str]]]:
    """A line this draft shares with a camp nearby but not overlapping (FR-RES-19): its dates fall
    within seven days either side of the draft's. Keyed by item id and by generic id. A named item
    always earns a note, since it is one physical thing wanted twice; a generic earns one only when
    the draft and that camp, added up by count or by name, would leave us short (FR-RES-15) — with
    enough units, each camp still gets its own. Each near camp is weighed on its own: two camps a
    fortnight apart never share gear with each other. Empty for nothing near; a hint before the
    block, since an overlap is refused by `conflicts` instead. Twin of `nearby` in reservations.ts.
    """
    if not draft.get("starts") or not draft.get("ends"):
        return {}
    window = _near_window(draft)
    others = [
        r
        for r in views.reservations(state)
        if r["id"] != exclude_id and not views.overlaps(r, draft) and views.overlaps(r, window)
    ]
    found: dict[str, list[dict[str, str]]] = {}

    def add(item_id: str, other: Draft) -> None:
        found.setdefault(item_id, []).append({"event": other.get("event") or "", "detail": _short_dates(other)})

    for other in others:
        theirs = set(views.named_items(state, other))
        for item_id in draft.get("items") or []:
            if item_id in theirs:
                add(item_id, other)

    for line in draft.get("generics") or []:
        generic_id = line["item_id"]
        owned = _owned(state, generic_id)

        def by_count(r: Draft, generic_id: str = generic_id) -> int:
            return sum(g["quantity"] for g in r.get("generics") or [] if g["item_id"] == generic_id)

        def by_name(r: Draft, generic_id: str = generic_id) -> set[str]:
            return {
                i for i in views.named_items(state, r) if (views.item(state, i) or {}).get("parent_id") == generic_id
            }

        for other in others:
            if not by_count(other) and not by_name(other):
                continue
            total = len(by_name(draft) | by_name(other)) + by_count(draft) + by_count(other)
            if total > owned:
                add(generic_id, other)

    return found


def near_label(notes: list[dict[str, str]]) -> str:
    """'Needed for Fall Camp, 2026-10-02 – 2026-10-04'. Joins more than one nearby camp with '; '."""
    return "Needed for " + "; ".join(f"{n['event']}, {n['detail']}" for n in notes)
