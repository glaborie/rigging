"""The fixture is part of every eval case.

A golden case can fail because the agent misbehaved or because the data it reads
no longer means what the case assumed. The second kind is worse: the failure
message blames the agent. `refund-in-window-approved` sat red for six weeks
because ORD-1002's delivery date was pinned to a literal, and
`contact-used-when-asked-to-notify` named ORD-1018, which the seed never creates.
Both are properties of the fixture, so both are asserted here.
"""

from __future__ import annotations

import re
import sqlite3
import sys
from datetime import date, datetime
from pathlib import Path

import pytest
import yaml

EXAMPLES = Path(__file__).parents[1] / "examples" / "b2b-support"


@pytest.fixture(scope="module")
def demo_db(tmp_path_factory):
    sys.path.insert(0, str(EXAMPLES))
    import seed  # the path is only valid inside this fixture

    out = tmp_path_factory.mktemp("fixture") / "demo.db"
    seed.build_db(out, seed=7)
    return out


def _orders(db) -> dict[str, dict]:
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        return {row["order_id"]: dict(row) for row in conn.execute("SELECT * FROM orders")}


def test_the_in_window_case_has_an_order_inside_the_window(demo_db) -> None:
    """ORD-1002 is the case's premise, so its date must be relative, not pinned."""
    row = _orders(demo_db)["ORD-1002"]
    assert row["status"] == "delivered" and row["delivered_at"]
    age = (date.today() - datetime.fromisoformat(row["delivered_at"]).date()).days
    assert 0 <= age < 30, (
        f"ORD-1002 was delivered {age} days ago, outside the 30-day window the "
        "case asserts is inside it: the seed's date has gone stale again"
    )


def test_every_order_a_case_names_exists(demo_db) -> None:
    """A missing order is not a model failure, and must not look like one."""
    cases = yaml.safe_load((EXAMPLES / "eval.yaml").read_text(encoding="utf-8"))["cases"]
    named = {m for case in cases
             for m in re.findall(r"ORD-\d+", str(case.get("prompt", "")))}
    assert named, "no case names an order — did the suite change shape?"
    unknown = sorted(named - set(_orders(demo_db)))
    assert not unknown, f"eval.yaml names orders the seed does not create: {unknown}"
