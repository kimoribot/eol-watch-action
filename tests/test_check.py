"""Offline tests for eol-watch-action: parser, EOL date logic, summary output,
action metadata. Run: python3 -m pytest tests -q"""
import json
import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import check  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TODAY = date(2026, 12, 24)


def lock():
    return {
        "lockfileVersion": 3,
        "packages": {
            "": {"name": "demo", "engines": {"node": ">=16"}},
            "node_modules/left-pad": {"version": "1.3.0", "deprecated": "use String.prototype.padStart()"},
            "node_modules/fresh": {"version": "0.5.2"},
        },
    }


CYCLES = [
    {"cycle": "16", "eol": "2023-09-11"},
    {"cycle": "18", "eol": "2025-04-30"},
    {"cycle": "22", "eol": "2027-04-30"},
    {"cycle": "24", "eol": False},
]


def test_deprecated_from_lockfile():
    deps = check.deprecated_packages(lock())
    assert [d["name"] for d in deps] == ["left-pad"]
    assert "padStart" in deps[0]["message"]


def test_v1_lock_says_nothing_instead_of_guessing():
    findings = check.analyze({"lockfileVersion": 1, "dependencies": {"left-pad": {"version": "1.3.0"}}},
                             "", "", 90, TODAY)
    assert any(f["kind"] == "note" and "v1" in f["item"] for f in findings)
    assert not any(f["kind"] == "deprecated package" for f in findings)


def test_runtime_past_eol_and_soon(monkeypatch):
    monkeypatch.setattr(check, "fetch_cycles", lambda p: CYCLES)
    f = check.analyze(lock(), "node", ">=16", 90, TODAY)
    past = [x for x in f if x["state"] == "past" and "node" in x["kind"]]
    assert past and "end of life 2023-09-11" in past[0]["detail"]
    f22 = check.analyze({"lockfileVersion": 3, "packages": {"": {"engines": {"node": ">=22"}}}},
                        "node", ">=22", 90, date(2027, 2, 1))
    soon = [x for x in f22 if x["state"] == "soon"]
    assert soon and "in 88 days" in soon[0]["detail"]


def test_unknown_and_unreachable_are_honest(monkeypatch):
    monkeypatch.setattr(check, "fetch_cycles", lambda p: CYCLES)
    f = check.analyze(lock(), "node", ">=99", 90, TODAY)
    assert any(x["state"] == "unknown" and "matches" in x["detail"] for x in f)

    def boom(p):
        raise OSError("down")
    monkeypatch.setattr(check, "fetch_cycles", boom)
    f = check.analyze(lock(), "node", ">=16", 90, TODAY)
    assert any(x["state"] == "unknown" and "unreachable" in x["detail"] for x in f)


def test_no_eol_date_is_unknown():
    state, d = check.eol_status({"eol": False}, TODAY)
    assert state == "unknown" and d is None
    assert check.eol_status({"eol": "2026-01-01"}, TODAY)[0] == "past"


def test_render_table_and_attribution():
    findings = check.analyze(lock(), "", "", 90, TODAY)
    text = check.render(findings)
    assert "| Result | Item | Detail |" in text
    assert "left-pad@1.3.0" in text
    assert "endoflife.date" in text
    assert "No end-of-life" not in text


def test_action_metadata():
    import re
    y = open(os.path.join(ROOT, "action.yml")).read()
    for key in ("name:", "description:", "inputs:", "outputs:", "runs:"):
        assert key in y
    assert re.search(r"using: composite", y)
    for inp in ("lockfile:", "runtime:", "warn-within-days:", "fail-on:"):
        assert inp in y


def test_sample_lockfile_is_valid():
    data = json.load(open(os.path.join(ROOT, "sample", "package-lock.json")))
    assert data["lockfileVersion"] == 3
    assert any(m.get("deprecated") for m in data["packages"].values())


if __name__ == "__main__":
    raise SystemExit("run: python3 -m pytest tests -q")
