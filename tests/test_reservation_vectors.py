"""Run the shared reservation-clash vectors. The TypeScript suite runs the same files."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from gear_tracker import views
from gear_tracker.conflicts import conflicts, nearby, over_stock

VECTORS = sorted((Path(__file__).resolve().parents[1] / "vectors" / "reservations").glob("*.json"))


def test_there_are_vectors():
    assert VECTORS


@pytest.mark.parametrize("path", VECTORS, ids=lambda p: p.stem)
def test_vector(path: Path):
    vector = json.loads(path.read_text())
    state = vector["state"]
    draft = vector["draft"] if "draft" in vector else views.reservation(state, vector["draft_from"])
    assert draft is not None
    found = conflicts(state, draft, vector.get("exclude"))
    assert found == vector["conflicts"], vector["name"]
    short = over_stock(state, draft, vector.get("saved"))
    assert short == vector.get("over_stock", []), vector["name"]
    if "as_read" in vector:
        assert {k: draft[k] for k in ("items", "generics")} == vector["as_read"], vector["name"]
    if "nearby" in vector:
        assert nearby(state, draft, vector.get("exclude")) == vector["nearby"], vector["name"]
