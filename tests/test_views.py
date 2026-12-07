"""views.py: pure functions over a replayed state. Pools and reservations are exercised here
directly; the rest is through tests/test_assistant.py, which calls these through the assistant.
"""

from __future__ import annotations

from gear_tracker import views
from gear_tracker.views import (
    DAY_MS,
    categories_of,
    category_items,
    codes_for,
    current_code,
    has_gear_out,
    is_pool,
    pool_counts,
    remaining,
    rows,
    what_is_out,
)


def test_is_pool():
    assert is_pool({"pool": True})
    assert not is_pool({"pool": False})
    assert not is_pool({})


def test_pool_counts_owned_in_and_out_by_holder():
    """Owned is in plus every holder's count (FR-INV-36); a holder back at zero is not listed."""
    it = {"pool_in": 4, "pool_out": {"bob": 3, "carol": 0}}
    assert pool_counts(it) == {"owned": 7, "in": 4, "missing": 0, "out": [{"holder_id": "bob", "count": 3}]}


def test_pool_counts_with_nothing_out():
    assert pool_counts({"pool_in": 10}) == {"owned": 10, "in": 10, "missing": 0, "out": []}


def test_pool_counts_owned_includes_what_is_missing():
    it = {"pool_in": 4, "pool_out": {"bob": 3}, "pool_missing": 2}
    assert pool_counts(it) == {"owned": 9, "in": 4, "missing": 2, "out": [{"holder_id": "bob", "count": 3}]}


def test_rows_match_the_description_and_list_name_matches_first():
    """FR-INV-79 to FR-INV-81. A unit matches its generic's description; a generic's row ranks by its best match."""
    state = {
        "item": {
            "stove": {"id": "stove", "name": "Stove", "status": "in", "description": "Spare tent poles"},
            "t1": {"id": "t1", "name": "Tent 1", "status": "in"},
            "tents": {"id": "tents", "name": "4-person tent", "generic": True, "description": "Blue fly"},
            "u1": {"id": "u1", "parent_id": "tents", "number": "1", "status": "in"},
            "tarp": {"id": "tarp", "name": "Tarp", "status": "in"},
        },
    }
    assert [r["name"] for r in rows(state, "tent")] == ["4-person tent", "Tent 1", "Stove"]
    assert [r["name"] for r in rows(state, "blue")] == ["4-person tent"]
    assert [r["name"] for r in rows(state, "poles tent")] == ["Stove"]
    assert [views.display_name(state, it) for it in views.search(state, "blue 1")] == ["4-person tent #1"]


def test_rows_matches_a_pool_to_a_location_filter():
    """FR-INV-25. A pool has no units for search() to filter on location; rows() checks its home."""
    state = {
        "item": {
            "bowls": {"name": "Bowls", "generic": True, "pool": True, "pool_in": 3, "home_location_id": "cold"},
        },
    }
    assert [r["name"] for r in rows(state, location_id="cold")] == ["Bowls"]
    assert rows(state, location_id="warm") == []


def test_rows_matches_a_pool_to_a_status_filter():
    """ "in" means stock on the shelf; "out" means anything checked out; "missing" means a missing count above zero."""
    state = {
        "item": {
            "bowls": {"name": "Bowls", "generic": True, "pool": True, "pool_in": 3, "pool_out": {"bob": 4}},
            "cups": {"name": "Cups", "generic": True, "pool": True, "pool_in": 0, "pool_out": {}},
            "pegs": {"name": "Pegs", "generic": True, "pool": True, "pool_in": 9, "pool_missing": 1},
        }
    }
    assert [r["name"] for r in rows(state, status="in")] == ["Bowls", "Pegs"]
    assert [r["name"] for r in rows(state, status="out")] == ["Bowls"]
    assert [r["name"] for r in rows(state, status="missing")] == ["Pegs"]


def test_rows_filters_by_what_is_not_set_up():
    """FR-INV-51. Items, units and pools; a released code is no code; a generic shows for its matching units only."""
    state = {
        "location": {"cold": {"name": "Cold"}, "c": {"name": "C"}},
        "item": {
            "tent": {"id": "tent", "name": "Tent", "home_location_id": "cold", "sub_location": "shelf 4"},
            "lamp": {"id": "lamp", "name": "Lamp"},
            "stove": {"id": "stove", "name": "Stove", "home_location_id": "c"},
            "bowls": {"id": "bowls", "name": "Bowls", "generic": True, "pool": True, "pool_in": 3},
            "mugs": {
                "id": "mugs",
                "name": "Mugs",
                "generic": True,
                "pool": True,
                "pool_in": 3,
                "home_location_id": "cold",
                "sub_location": "s1",
            },
            "pegs": {"id": "pegs", "name": "Pegs", "generic": True},
            "tarp": {"id": "tarp", "name": "Tarp", "generic": True},
            "tarp1": {"id": "tarp1", "parent_id": "tarp", "number": "1", "home_location_id": "c", "sub_location": "a"},
            "tarp2": {"id": "tarp2", "parent_id": "tarp", "number": "2", "home_location_id": "c"},
        },
        "code": {
            "C1": {"item_id": "tent", "bound_at": 1},
            "C2": {"item_id": "mugs", "bound_at": 1},
            "C3": {"item_id": "tarp1", "bound_at": 1},
            "C4": {"item_id": None, "bound_at": 1},
        },
    }

    def names(needs):
        return [r["name"] for r in rows(state, needs=needs)]

    assert names("code") == ["Bowls", "Lamp", "Stove", "Tarp"]
    assert names("location") == ["Bowls", "Lamp"]
    assert names("shelf") == ["Bowls", "Lamp", "Stove", "Tarp"]
    assert "Pegs" in [r["name"] for r in rows(state)]
    tarp = next(r for r in rows(state, needs="shelf") if r["name"] == "Tarp")
    assert [u["id"] for u in tarp["units"]] == ["tarp2"]


def test_rows_counts_a_blank_shelf_and_a_gone_location_as_not_set():
    """FR-INV-51."""
    state = {
        "location": {"cold": {"name": "Cold"}, "shed": {"name": "Shed", "deleted": True}},
        "item": {
            "a": {"id": "a", "name": "A", "home_location_id": "cold", "sub_location": "  "},
            "b": {"id": "b", "name": "B", "home_location_id": "shed", "sub_location": "s"},
            "c": {"id": "c", "name": "C", "home_location_id": "nowhere", "sub_location": "s"},
            "d": {"id": "d", "name": "D", "home_location_id": "cold", "sub_location": "s"},
        },
    }
    assert [r["name"] for r in rows(state, needs="shelf")] == ["A"]
    assert [r["name"] for r in rows(state, needs="location")] == ["B", "C"]


def test_what_is_out_lists_a_pool_once_per_holder():
    """FR-RPT-11. A pool holder's entry carries a count, not days or an event: a count can be
    the sum of check-outs at different times under different events."""
    state = {
        "item": {
            "bowls": {
                "name": "Bowls",
                "generic": True,
                "pool": True,
                "pool_in": 3,
                "pool_out": {"bob": 4, "carol": 2},
            },
            "tent-1": {
                "name": "Tent",
                "status": "out",
                "holder_id": "bob",
                "since": 1000,
                "movement": {"event": "Fall Camp"},
            },
        },
        "user": {"bob": {"name": "Bob"}, "carol": {"name": "Carol"}},
    }
    report = what_is_out(state, now=1000 + DAY_MS)
    by_holder = {h["holder"]: h["items"] for h in report["holders"]}
    assert by_holder["Bob"] == [
        {"item_id": "tent-1", "name": "Tent", "days": 1, "event": "Fall Camp", "overdue": False},
        # A pool's entry carries the same fields as an ordinary one, for parity with reports.ts,
        # even though days, event, and overdue mean nothing for it (FR-RPT-11).
        {"item_id": "bowls", "name": "Bowls", "days": 0, "event": None, "overdue": False, "count": 4},
    ]
    assert by_holder["Carol"] == [
        {"item_id": "bowls", "name": "Bowls", "days": 0, "event": None, "overdue": False, "count": 2}
    ]
    assert report["total"] == 3
    assert report["overdue"] == 0


def test_what_is_out_skips_a_pool_with_nothing_out():
    state = {"item": {"bowls": {"name": "Bowls", "generic": True, "pool": True, "pool_in": 20, "pool_out": {}}}}
    assert what_is_out(state, now=0) == {"holders": [], "total": 0, "overdue": 0}


def test_what_is_out_skips_a_retired_pool():
    """A retired pool is written off; its holders no longer show as having it out."""
    state = {
        "item": {"bowls": {"name": "Bowls", "generic": True, "pool": True, "retired": True, "pool_out": {"bob": 2}}},
        "user": {"bob": {"name": "Bob"}},
    }
    assert what_is_out(state, now=0) == {"holders": [], "total": 0, "overdue": 0}


def test_remaining_reads_a_pool_lines_done_count_from_the_lots_still_out():
    """FR-RES-13, FR-RES-36. Two check-outs for the same reservation add up, capped at the line's quantity.
    Gear that came back no longer counts, though pool_reservations still does."""
    state = {
        "item": {
            "bowls": {
                "name": "Bowls",
                "generic": True,
                "pool": True,
                "pool_in": 2,
                "pool_out": {"alice": 8},
                "pool_lots": {
                    "alice": [
                        {"id": "m1", "count": 3, "event": "Fall Camp", "reservation_id": "r-fall", "at": 1},
                        {"id": "m2", "count": 5, "event": "Fall Camp", "reservation_id": "r-fall", "at": 2},
                    ]
                },
                "pool_reservations": {"r-fall": 8},
            }
        },
        "reservation": {
            "r-fall": {
                "event": "Fall Camp",
                "starts": "2026-10-02",
                "ends": "2026-10-04",
                "items": [],
                "generics": [{"item_id": "bowls", "quantity": 4}],
            }
        },
    }
    r = state["reservation"]["r-fall"] | {"id": "r-fall"}
    assert remaining(state, r)["generics"] == [{"item_id": "bowls", "name": "Bowls", "quantity": 4, "done": 4}]


def test_remaining_pool_line_is_not_done_for_a_different_reservation():
    """A repeat camp does not read as packed: another reservation's count, even under the same
    event name, does not count toward this one's (FR-RES-13)."""
    state = {
        "item": {
            "bowls": {
                "name": "Bowls",
                "generic": True,
                "pool": True,
                "pool_in": 6,
                "pool_out": {"alice": 4},
                "pool_lots": {
                    "alice": [{"id": "m1", "count": 4, "event": "Fall Camp", "reservation_id": "r-other", "at": 1}]
                },
                "pool_reservations": {"r-other": 4},
            }
        },
        "reservation": {
            "r-fall": {
                "event": "Fall Camp",
                "starts": "2026-10-02",
                "ends": "2026-10-04",
                "items": [],
                "generics": [{"item_id": "bowls", "quantity": 4}],
            }
        },
    }
    r = state["reservation"]["r-fall"] | {"id": "r-fall"}
    assert remaining(state, r)["generics"][0]["done"] == 0


def test_remaining_generic_line_does_not_count_a_retired_unit():
    state = {
        "item": {
            "tents": {"name": "4-person tent", "generic": True},
            "t1": {
                "parent_id": "tents",
                "number": "1",
                "status": "out",
                "retired": True,
                "movement": {"event": "Fall Camp", "reservation_id": "r-fall"},
            },
            "t2": {
                "parent_id": "tents",
                "number": "2",
                "status": "out",
                "movement": {"event": "Fall Camp", "reservation_id": "r-fall"},
            },
        },
        "reservation": {
            "r-fall": {
                "event": "Fall Camp",
                "starts": "2026-10-02",
                "ends": "2026-10-04",
                "items": [],
                "generics": [{"item_id": "tents", "quantity": 2}],
            }
        },
    }
    r = state["reservation"]["r-fall"] | {"id": "r-fall"}
    assert remaining(state, r)["generics"][0]["done"] == 1


def test_remaining_does_not_tick_a_repeat_event_name_from_a_different_reservation():
    """Two reservations can share an event name (a camp held again next year); a check-out under
    the first must not tick the second (FR-RES-13)."""
    state = {
        "item": {
            "tents": {"name": "4-person tent", "generic": True},
            "t1": {
                "parent_id": "tents",
                "number": "1",
                "status": "out",
                "movement": {"event": "Fall Camp", "reservation_id": "r-2025"},
            },
        },
        "reservation": {
            "r-2025": {
                "event": "Fall Camp",
                "starts": "2025-10-02",
                "ends": "2025-10-04",
                "items": [],
                "generics": [{"item_id": "tents", "quantity": 1}],
            },
            "r-2026": {
                "event": "Fall Camp",
                "starts": "2026-10-02",
                "ends": "2026-10-04",
                "items": [],
                "generics": [{"item_id": "tents", "quantity": 1}],
            },
        },
    }
    r2026 = state["reservation"]["r-2026"] | {"id": "r-2026"}
    assert remaining(state, r2026)["generics"][0]["done"] == 0


# --- rows: a pool is its own kind --------------------------------------------------------


def test_rows_gives_a_pool_its_own_kind_and_counts_with_no_units():
    state = {"item": {"bowls": {"name": "Bowls", "generic": True, "pool": True, "pool_in": 5}}}
    row = rows(state)[0]
    assert row["kind"] == "pool"
    assert row["counts"] == {"owned": 5, "in": 5, "missing": 0, "out": []}
    assert "units" not in row


def test_rows_counts_a_generic_over_all_its_live_units_not_only_the_filtered_ones():
    state = {
        "item": {
            "tent": {"name": "Tent", "generic": True},
            "a": {"parent_id": "tent", "number": "1", "status": "in"},
            "b": {"parent_id": "tent", "number": "2", "status": "out"},
            "c": {"parent_id": "tent", "number": "3", "status": "in", "missing": True},
            "d": {"parent_id": "tent", "number": "4", "status": "in", "retired": True},
        }
    }
    [row] = rows(state, status="out")
    assert [u["id"] for u in row["units"]] == ["b"]
    assert row["counts"] == {"in": 1, "out": 1, "missing": 1}


# --- codes_for and current_code -----------------------------------------------------------


def test_codes_for_lists_the_current_code_first_and_skips_released_ones():
    state = {
        "item": {"stove": {"name": "Camp stove"}, "dup": {"name": "Stove", "merged_into": "stove"}},
        "code": {
            "AAAAAAAAAA": {"item_id": "stove", "bound_at": 1000},
            "BBBBBBBBBB": {"item_id": "dup", "bound_at": 2000},
            "CCCCCCCCCC": {"item_id": None, "bound_at": 3000},
            "DDDDDDDDDD": {"item_id": "other", "bound_at": 4000},
        },
    }
    assert codes_for(state, "stove") == ["BBBBBBBBBB", "AAAAAAAAAA"]
    assert codes_for(state, "other") == ["DDDDDDDDDD"]
    assert codes_for(state, "dup") == []


def test_current_code_breaks_a_tie_on_bound_at_by_the_larger_id():
    state = {
        "item": {"stove": {"name": "Camp stove"}},
        "code": {
            "AAAAAAAAAA": {"item_id": "stove", "bound_at": 1000},
            "ZZZZZZZZZZ": {"item_id": "stove", "bound_at": 1000},
        },
    }
    assert current_code(state, "stove") == "ZZZZZZZZZZ"


# --- category_items: a deleted category still sees what pointed at it -----------------


def test_category_items_finds_an_item_after_its_category_is_deleted():
    state = {
        "item": {"stove": {"name": "Camp stove", "category_ids": ["camping"]}},
        "category": {"camping": {"name": "Camping", "deleted": True}},
    }
    assert [it["name"] for it in category_items(state, "camping")] == ["Camp stove"]


def test_category_items_leaves_out_a_merged_duplicate():
    state = {
        "item": {
            "stove": {"name": "Camp stove", "category_ids": ["camping"]},
            "dup": {"name": "Camp stove", "category_ids": ["camping"], "merged_into": "stove"},
        },
        "category": {"camping": {"name": "Camping"}},
    }
    assert [it["id"] for it in category_items(state, "camping")] == ["stove"]


# --- has_gear_out: an ordinary item, a generic's units, and a pool -----------------------


def test_has_gear_out_for_an_ordinary_item():
    assert has_gear_out({}, {"status": "out"})
    assert not has_gear_out({}, {"status": "in"})


def test_has_gear_out_for_a_pool():
    it = {"id": "bowls", "generic": True, "pool": True, "pool_out": {"bob": 2}}
    assert has_gear_out({}, it)
    assert not has_gear_out({}, {"id": "bowls", "generic": True, "pool": True, "pool_out": {"bob": 0}})


def test_has_gear_out_for_a_generic_with_a_unit_out():
    state = {
        "item": {
            "tents": {"name": "4-person tent", "generic": True},
            "t1": {"parent_id": "tents", "number": "1", "status": "out"},
        }
    }
    assert has_gear_out(state, state["item"]["tents"] | {"id": "tents"})
    state["item"]["t1"]["status"] = "in"
    assert not has_gear_out(state, state["item"]["tents"] | {"id": "tents"})


def test_what_is_out_splits_a_pool_by_event():
    """FR-RPT-11. Names that differ only in case and spacing are one line."""

    def lot(id_: str, count: int, event: str) -> dict:
        return {"id": id_, "count": count, "event": event, "reservation_id": None, "at": 1}

    state = {
        "item": {
            "bowls": {
                "name": "Bowls",
                "generic": True,
                "pool": True,
                "pool_out": {"bob": 8},
                "pool_lots": {"bob": [lot("a", 3, "Fall Camp"), lot("b", 2, "fall  camp"), lot("c", 1, "Meeting")]},
            }
        },
        "user": {"bob": {"name": "Bob"}},
    }
    rows = what_is_out(state, now=0)["holders"][0]["items"]
    assert [(r["event"], r["count"]) for r in rows] == [("Fall Camp", 5), ("Meeting", 1), (None, 2)]


def test_remaining_does_not_count_gear_at_a_cleaners_home_as_packed():
    """FR-RES-36."""
    lot = {"id": "m1", "count": 3, "event": "Fall Camp", "reservation_id": "r-fall", "at": 1}
    state = {
        "item": {
            "stove": {
                "name": "Stove",
                "status": "out",
                "movement": {"id": "m2", "reservation_id": "r-fall", "cleaner": "Smith"},
            },
            "bowls": {
                "name": "Bowls",
                "generic": True,
                "pool": True,
                "pool_in": 1,
                "pool_out": {"alice": 3},
                "pool_lots": {"alice": [{**lot, "cleaner": "Smith"}]},
                "pool_reservations": {"r-fall": 3},
            },
        },
        "reservation": {
            "r-fall": {
                "event": "Fall Camp",
                "starts": "2026-10-02",
                "ends": "2026-10-04",
                "items": ["stove"],
                "generics": [{"item_id": "bowls", "quantity": 3}],
            }
        },
    }
    rem = remaining(state, state["reservation"]["r-fall"] | {"id": "r-fall"})
    assert [row["item_id"] for row in rem["items"]] == ["stove"]
    assert rem["items"][0]["cleaner"] == "Smith"
    assert rem["generics"][0]["done"] == 0


def test_remaining_does_not_count_pool_gear_that_came_back():
    """FR-RES-36. pool_reservations still says 8, but 5 came back and 3 are at a family's home."""
    lots = [
        {"id": "m1", "count": 3, "event": "Fall Camp", "reservation_id": "r-fall", "at": 1, "cleaner": "Smith"},
    ]
    state = {
        "item": {
            "bowls": {
                "name": "Bowls",
                "generic": True,
                "pool": True,
                "pool_in": 5,
                "pool_out": {"alice": 3},
                "pool_lots": {"alice": lots},
                "pool_reservations": {"r-fall": 8},
            }
        },
        "reservation": {
            "r-fall": {"event": "Fall Camp", "items": [], "generics": [{"item_id": "bowls", "quantity": 8}]}
        },
    }
    r = state["reservation"]["r-fall"] | {"id": "r-fall"}
    assert remaining(state, r)["generics"][0]["done"] == 0


def test_a_person_home_reads_as_kept_by_and_goes_inactive_with_the_person():
    state = {
        "user": {"sam": {"name": "Sam", "active": True}},
        "item": {"pole": {"id": "pole", "name": "Flagpole", "home_user_id": "sam", "sub_location": "ignored"}},
    }
    assert views.home_label(state, state["item"]["pole"]) == "Kept by Sam"
    state["user"]["sam"]["active"] = False
    assert views.home_label(state, state["item"]["pole"]) == "Kept by Sam (inactive)"


def test_search_filters_by_the_person_who_keeps_gear_and_not_by_home_text():
    state = {
        "user": {"sam": {"name": "Sam"}, "kim": {"name": "Kim"}},
        "location": {"cold": {"name": "Cold locker"}},
        "item": {
            "pole": {"id": "pole", "name": "Flagpole", "home_user_id": "sam", "status": "in"},
            "box": {"id": "box", "name": "Badge box", "home_user_id": "kim", "status": "in"},
            "tent": {"id": "tent", "name": "Tent", "home_location_id": "cold", "status": "in"},
        },
    }
    assert [it["id"] for it in views.search(state, home_user_id="sam")] == ["pole"]
    # The home is a filter, not search text, the same as the app.
    assert views.search(state, "kept by kim") == []
    assert views.search(state, "cold") == []
    assert [it["id"] for it in views.search(state, needs="location")] == []
    assert [r["item"]["id"] for r in views.rows(state, home_user_id="kim")] == ["box"]


def test_gear_kept_by_a_person_is_not_what_is_out():
    state = {
        "user": {"sam": {"name": "Sam"}},
        "item": {"pole": {"id": "pole", "name": "Flagpole", "home_user_id": "sam", "status": "in"}},
    }
    assert views.what_is_out(state, 10**13)["total"] == 0


def test_categories_of_lists_by_name_whatever_the_stored_order():
    state = {
        "item": {"stove": {"name": "Stove", "category_ids": ["b", "a"]}},
        "category": {"a": {"name": "Alpha"}, "b": {"name": "Bravo"}},
    }
    assert categories_of(state, state["item"]["stove"]) == ["a", "b"]


def test_categories_of_sorts_names_without_regard_to_case():
    state = {
        "item": {"stove": {"name": "Stove", "category_ids": ["a", "b"]}},
        "category": {"a": {"name": "alpha"}, "b": {"name": "Bravo"}},
    }
    assert categories_of(state, state["item"]["stove"]) == ["a", "b"]


def test_pool_blockers_cap_at_three():
    assert views.describe_blockers(["a", "b", "c", "d", "e"]) == "a, b, c, and 2 more"
    assert views.describe_blockers(["a"]) == "a"
