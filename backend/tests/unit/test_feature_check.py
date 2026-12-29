"""A feature counts as done only while the code the AI pointed at is really there."""

from __future__ import annotations

from pathlib import Path

from app.services.generation.feature_check import feature_view


def test_claims_are_checked_against_the_files(tmp_path: Path) -> None:
    root = tmp_path / "app"
    root.mkdir()
    (root / "app.js").write_text("function deleteHabit(i) {}\nconst addButton = 1;\n", encoding="utf-8")
    (tmp_path / "secret.js").write_text("function stealData() {}\n", encoding="utf-8")
    features = ["Delete a habit", "Add a habit", "Reset", "Export", "Outside", "Vague"]
    claims = [
        {"number": 1, "implemented": True, "file": "app.js", "name": "deleteHabit"},
        {"number": 2, "implemented": True, "file": "app.js", "name": "addButton"},
        {"number": 3, "implemented": False, "file": "app.js", "name": "deleteHabit"},  # the AI said no
        {"number": 4, "implemented": True, "file": "app.js", "name": "exportHabits"},  # not in the code
        {"number": 5, "implemented": True, "file": "../secret.js", "name": "stealData"},  # never read outside
        {"number": 6, "implemented": True, "file": "app.js", "name": "function"},  # proves nothing
    ]
    view = feature_view(features, claims, root)
    assert [f["confirmed"] for f in view] == [True, True, False, False, False, False]
    assert view[0] == {"text": "Delete a habit", "confirmed": True, "file": "app.js", "name": "deleteHabit"}
    assert feature_view(features, None, root) is None  # never checked
    assert [f["confirmed"] for f in feature_view(["Delete"], [{"number": 1, "implemented": True, "file": "app.js",
                                                              "name": "deleteHabi"}], root)] == [False]  # whole names only
