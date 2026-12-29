"""Offline tests for eol-watch-action: parser, EOL date logic, summary output,
action metadata. Run: python3 -m pytest tests -q"""
import json
import os
import sys
import tempfile
import urllib.error
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import check  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SAMPLE = os.path.join(ROOT, "sample")
FIXTURES = os.path.join(ROOT, "tests", "fixtures")
TODAY = date(2026, 12, 24)


def read_sample(name):
    with open(os.path.join(SAMPLE, name), encoding="utf-8") as f:
        return f.read()


def read_fixture(name):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as f:
        return f.read()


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


# --------------------------------------------------------------------------
# lockfile detection


def test_lockfile_kind_detects_by_filename():
    assert check.lockfile_kind("package-lock.json") == "npm"
    assert check.lockfile_kind("app/package-lock.json") == "npm"
    assert check.lockfile_kind("poetry.lock") == "poetry"
    assert check.lockfile_kind("sub/uv.lock") == "uv"
    assert check.lockfile_kind("pyproject.toml") == "pyproject"
    assert check.lockfile_kind("docker/Dockerfile") == "dockerfile"
    assert check.lockfile_kind("Dockerfile.dev") == "dockerfile"
    assert check.lockfile_kind("yarn.lock") == "yarn"
    assert check.lockfile_kind("web/yarn.lock") == "yarn"
    assert check.lockfile_kind("pnpm-lock.yaml") == "pnpm"
    assert check.lockfile_kind("services/api/pnpm-lock.yaml") == "pnpm"
    assert check.lockfile_kind("go.mod") == "gomod"
    assert check.lockfile_kind("Cargo.lock") == "cargo"
    assert check.lockfile_kind("Cargo.toml") == ""  # manifest, not a lock: never pretend
    assert check.lockfile_kind("requirements.txt") == ""


# --------------------------------------------------------------------------
# Python lockfile parsers


def test_parse_poetry_lock_pins():
    pins, note = check.parse_poetry_lock(read_sample("poetry.lock"))
    assert note == ""
    assert {"name": "requests", "version": "2.31.0"} in pins
    assert {"name": "colorama", "version": "0.4.6"} in pins
    assert all(p["name"] and p["version"] for p in pins)


def test_parse_uv_lock_pins():
    pins, note = check.parse_uv_lock(read_sample("uv.lock"))
    assert note == ""
    assert {"name": "certifi", "version": "2024.2.2"} in pins
    assert {"name": "idna", "version": "3.6"} in pins


def test_parse_pyproject_pins_exact_only():
    pins, unpinned, note = check.parse_pyproject(read_sample("pyproject.toml"))
    assert note == ""
    got = {p["name"]: p["version"] for p in pins}
    assert got["requests"] == "2.31.0"        # poetry string pin
    assert got["pytest"] == "8.0.0"           # poetry dev group
    assert got["click"] == "8.1.7"            # PEP-621 project.dependencies
    assert got["arrow"] == "1.2.3"            # PEP-621 optional-dependencies
    assert got["coverage"] == "7.4.0"         # PEP-735 dependency-groups
    assert "urllib3" not in got and "rich" not in got  # ranges: counted, never guessed
    assert unpinned == 2  # urllib3 + rich; poetry's `python = "^3.11"` is not a package


def test_pyproject_broken_toml_is_an_honest_note():
    pins, unpinned, note = check.parse_pyproject("this is = = not toml")
    assert pins == [] and "no verdict" in note


# --------------------------------------------------------------------------
# PyPI checks (network stubbed)


def http_error(code):
    return urllib.error.HTTPError("https://pypi.org/pypi/x/1/json", code, "err", {}, None)


def stub_pypi(monkeypatch, table):
    """table: {(name, version): dict | Exception}."""
    def fake(name, version, timeout=15):
        result = table[(name, version)]
        if isinstance(result, Exception):
            raise result
        return result
    monkeypatch.setattr(check, "fetch_pypi", fake)


def test_pypi_flags_yanked_and_deprecated(monkeypatch):
    stub_pypi(monkeypatch, {
        ("badpkg", "1.0.0"): {"info": {"yanked": True, "yanked_reason": "security hole"},
                              "urls": [{"yanked": True, "yanked_reason": "security hole"}]},
        ("oldpkg", "2.0.0"): {"info": {"yanked": False,
                                       "classifiers": ["Topic :: Software Development :: Deprecated"]}},
        ("goodpkg", "3.0.0"): {"info": {"yanked": False,
                                        "classifiers": ["Programming Language :: Python :: 3"]}},
    })
    f = check.check_python_packages(
        [{"name": "badpkg", "version": "1.0.0"}, {"name": "oldpkg", "version": "2.0.0"},
         {"name": "goodpkg", "version": "3.0.0"}], TODAY)
    bad = [x for x in f if x["item"].startswith("badpkg")][0]
    assert bad["state"] == "past" and bad["kind"] == "yanked package"
    assert "security hole" in bad["detail"] and bad["source"] == "pypi.org"
    old = [x for x in f if x["item"].startswith("oldpkg")][0]
    assert old["state"] == "past" and old["kind"] == "deprecated package"
    assert not [x for x in f if x["item"].startswith("goodpkg")]  # clean package, no finding


def test_pypi_all_clear_is_stated_not_silent(monkeypatch):
    stub_pypi(monkeypatch, {("goodpkg", "3.0.0"): {"info": {"yanked": False, "classifiers": []}}})
    f = check.check_python_packages([{"name": "goodpkg", "version": "3.0.0"}], TODAY)
    assert any(x["state"] == "ok" and "1 Python packages checked" in x["item"] for x in f)


def test_pypi_private_classifier_is_not_deprecated():
    data = {"info": {"classifiers": ["Private :: Do Not Upload",
                                     "Framework :: Django :: 4.2"]}}
    assert check.pypi_deprecation(data) == ""
    assert check.pypi_deprecation({"info": {"classifiers": ["Intended Audience :: Developers"]}}) == ""


def test_pypi_unknowns_stay_unknown(monkeypatch):
    stub_pypi(monkeypatch, {
        ("ghost", "0.1.0"): http_error(404),
        ("flaky", "1.0.0"): http_error(503),
        ("net", "1.0.0"): urllib.error.URLError("down"),
    })
    f = check.check_python_packages(
        [{"name": "ghost", "version": "0.1.0"}, {"name": "flaky", "version": "1.0.0"}], TODAY)
    assert all(x["state"] == "unknown" for x in f)
    assert any("no such release" in x["detail"] for x in f)
    assert any("HTTP 503" in x["detail"] for x in f)
    assert not any(x["state"] == "past" for x in f)  # unknown is never a guess


def test_pypi_unreachable_stops_quietly(monkeypatch):
    def boom(name, version, timeout=15):
        raise OSError("no network")
    monkeypatch.setattr(check, "fetch_pypi", boom)
    f = check.check_python_packages([{"name": "a", "version": "1"}], TODAY)
    assert len(f) == 1 and f[0]["state"] == "unknown" and "unreachable" in f[0]["detail"]


def test_pypi_lookup_limit_is_stated(monkeypatch):
    calls = []

    def fake(name, version, timeout=15):
        calls.append((name, version))
        return {"info": {"yanked": False, "classifiers": []}}

    monkeypatch.setattr(check, "fetch_pypi", fake)
    deps = [{"name": f"pkg{i}", "version": "1.0"} for i in range(5)]
    f = check.check_python_packages(deps, TODAY, max_lookups=2)
    assert len(calls) == 2  # capped, so a huge lockfile can't stall CI
    assert any(x["state"] == "unknown" and "first 2" in x["detail"] for x in f)


def test_analyze_python_lockfile_end_to_end(monkeypatch):
    stub_pypi(monkeypatch, {
        ("requests", "2.31.0"): {"info": {"yanked": False, "classifiers": []}},
        ("colorama", "0.4.6"): {"info": {"yanked": False, "classifiers": []}},
        ("pytz-deprecation-shim", "0.1.0.post0"): {
            "info": {"yanked": False,
                     "classifiers": ["Topic :: Software Development :: Deprecated"]}},
    })
    pins, unpinned, note = check.parse_python_lockfile(os.path.join(SAMPLE, "poetry.lock"))
    assert note == "" and unpinned == 0
    f = check.analyze({}, "", "", 90, TODAY, python_deps=pins,
                      python_unpinned=unpinned, lockfile="poetry.lock")
    flagged = [x for x in f if x["state"] == "past"]
    assert len(flagged) == 1 and flagged[0]["item"] == "pytz-deprecation-shim==0.1.0.post0"
    # a Python lockfile must not trigger the npm engines path
    assert not any("engines" in x["item"] for x in f)


# --------------------------------------------------------------------------
# Dockerfile base images


def test_parse_dockerfile_bases():
    bases = check.parse_dockerfile(read_sample("Dockerfile"))
    got = [(b["image"], b["tag"]) for b in bases]
    assert ("node", "20-alpine3.19") in got
    assert ("golang", "1.21") in got
    assert ("debian", "bookworm-slim") in got
    assert not any(img == "python" for img, _ in got)  # ${BASE} build-arg: skipped


def test_parse_dockerfile_skips_what_it_cannot_know():
    text = "\n".join([
        "FROM alpine:3.19 AS a",
        "FROM alpine:3.19 AS b",                       # duplicate collapses
        "FROM myco/private-image:1.0",                # not an official image
        "FROM redis:7",                               # official but not tracked
        "FROM node@sha256:aaaa",                      # digest-pinned
        "FROM python",                                # untagged
        "ARG X=1",
        "RUN echo 'FROM fake:1' ",
        "FROM golang:1.21 \\",                        # line continuation
        "  AS builder",
    ])
    got = [(b["image"], b["tag"]) for b in check.parse_dockerfile(text)]
    assert got == [("alpine", "3.19"), ("golang", "1.21")]


def test_tag_cycle_candidates():
    assert check.tag_cycle_candidates("20-alpine3.19") == ["20"]
    assert check.tag_cycle_candidates("3.12.1-slim") == ["3.12.1", "3.12", "3"]
    assert check.tag_cycle_candidates("bookworm-slim") == []


def test_docker_base_eol_and_skip(monkeypatch):
    cycles = {
        "node": [{"cycle": "20", "eol": "2026-04-30"}, {"cycle": "24", "eol": "2028-04-30"}],
        "go": [{"cycle": "1.21", "eol": "2024-08-13"}],
        "debian": [{"cycle": "12", "codename": "bookworm", "eol": "2028-06-30"}],
        "ubuntu": [{"cycle": "22.04", "codename": "jammy", "eol": "2027-06-01"}],
    }
    monkeypatch.setattr(check, "fetch_cycles", lambda p, **k: cycles.get(p, []))
    bases = check.parse_dockerfile(read_sample("Dockerfile"))
    f = check.check_dockerfile_bases(bases, TODAY, 90)
    by_item = {x["item"]: x for x in f}
    assert by_item["node:20-alpine3.19"]["state"] == "past"
    assert by_item["node:20-alpine3.19"]["source"] == "endoflife.date"
    assert by_item["golang:1.21"]["state"] == "past"
    assert "debian:bookworm-slim" not in by_item      # supported: nothing to say
    # ubuntu 22.04 EOL 2027-06-01 is >90 days out from TODAY: not reportable yet
    f2 = check.check_dockerfile_bases([{"image": "ubuntu", "tag": "22.04"}], TODAY, 90)
    assert f2 == []
    f3 = check.check_dockerfile_bases([{"image": "ubuntu", "tag": "22.04"}], TODAY, 300)
    assert f3 and f3[0]["state"] == "soon" and "in 159 days" in f3[0]["detail"]


def test_docker_unmatchable_and_unreachable_are_quiet_or_honest(monkeypatch):
    monkeypatch.setattr(check, "fetch_cycles", lambda p, **k: [{"cycle": "20", "eol": "2026-04-30"}])
    assert check.check_dockerfile_bases([{"image": "node", "tag": "nonsense"}], TODAY, 90) == []
    assert check.check_dockerfile_bases([{"image": "node", "tag": "99"}], TODAY, 90) == []

    def boom(p, **k):
        raise OSError("down")
    monkeypatch.setattr(check, "fetch_cycles", boom)
    f = check.check_dockerfile_bases([{"image": "node", "tag": "20"}], TODAY, 90)
    assert len(f) == 1 and f[0]["state"] == "unknown" and "unreachable" in f[0]["detail"]


# --------------------------------------------------------------------------
# summary table + wiring


def test_summary_detail_table(monkeypatch):
    monkeypatch.setattr(check, "fetch_cycles", lambda p, **k: CYCLES)
    findings = check.analyze(lock(), "node", ">=16", 90, TODAY)
    text = check.render(findings, TODAY)
    assert "| Dependency | Version | Status | EOL date | Days left | Source |" in text
    assert "| deprecated package | 1.3.0 | past | — | — | package-lock.json |" in text
    assert "endoflife.date" in text
    row = [l for l in text.splitlines() if l.startswith("| node 16.x ")][0]
    past_days = (TODAY - date(2023, 9, 11)).days
    assert "2023-09-11" in row and f"past ({past_days}d)" in row
    # a soon finding shows a positive days-left count
    f22 = check.analyze({"lockfileVersion": 3, "packages": {"": {"engines": {"node": ">=22"}}}},
                        "node", ">=22", 90, date(2027, 2, 1))
    assert "| 88 |" in check.render(f22, date(2027, 2, 1))


def test_render_escapes_pipes_and_keeps_rows():
    text = check.render([{"kind": "a|b", "item": "x", "state": "unknown", "detail": "one\ntwo"}], TODAY)
    assert "a\\|b" in text and "one two" in text
    assert len([l for l in text.splitlines() if l.startswith("| ℹ️")]) == 1


def test_main_writes_summary_and_outputs(monkeypatch):
    monkeypatch.setattr(check, "fetch_cycles", lambda p, **k: [])  # sample/Dockerfile sits next to it
    stub_pypi(monkeypatch, {
        ("requests", "2.31.0"): {"info": {"yanked": False, "classifiers": []}},
        ("colorama", "0.4.6"): {"info": {"yanked": False, "classifiers": []}},
        ("pytz-deprecation-shim", "0.1.0.post0"): {
            "info": {"yanked": False,
                     "classifiers": ["Topic :: Software Development :: Deprecated"]}},
    })
    with tempfile.TemporaryDirectory() as tmp:
        summary, outputs = os.path.join(tmp, "s.md"), os.path.join(tmp, "o.txt")
        monkeypatch.setenv("EOLW_LOCKFILE", os.path.join(SAMPLE, "poetry.lock"))
        monkeypatch.setenv("EOLW_RUNTIME", "")
        monkeypatch.setenv("EOLW_FAIL_ON", "never")
        monkeypatch.setenv("EOLW_WARN_DAYS", "90")
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", summary)
        monkeypatch.setenv("GITHUB_OUTPUT", outputs)
        assert check.main() == 0  # fail-on never: never breaks the build
        text = open(summary, encoding="utf-8").read()
        assert "| Dependency | Version | Status | EOL date | Days left | Source |" in text
        assert "pytz-deprecation-shim==0.1.0.post0" in text and "pypi.org" in text
        assert "failing=1" in open(outputs, encoding="utf-8").read()


def test_main_dockerfile_lockfile(monkeypatch):
    cycles = {"node": [{"cycle": "20", "eol": "2026-04-30"}],
              "go": [{"cycle": "1.21", "eol": "2024-08-13"}],
              "debian": [{"cycle": "12", "codename": "bookworm", "eol": "2028-06-30"}]}
    monkeypatch.setattr(check, "fetch_cycles", lambda p, **k: cycles.get(p, []))
    with tempfile.TemporaryDirectory() as tmp:
        summary, outputs = os.path.join(tmp, "s.md"), os.path.join(tmp, "o.txt")
        monkeypatch.setenv("EOLW_LOCKFILE", os.path.join(SAMPLE, "Dockerfile"))
        monkeypatch.setenv("EOLW_FAIL_ON", "error")
        monkeypatch.setenv("EOLW_WARN_DAYS", "90")
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", summary)
        monkeypatch.setenv("GITHUB_OUTPUT", outputs)
        assert check.main() == 1  # fail-on error, and node:20 is past EOL
        text = open(summary, encoding="utf-8").read()
        assert "node:20-alpine3.19" in text and "golang:1.21" in text
        assert "debian:bookworm-slim" not in text  # supported base: not reported
        assert "failing=2" in open(outputs, encoding="utf-8").read()


def test_sample_files_parse():
    pins, note = check.parse_poetry_lock(read_sample("poetry.lock"))
    assert pins and note == ""
    pins, note = check.parse_uv_lock(read_sample("uv.lock"))
    assert pins and note == ""
    pins, unpinned, note = check.parse_pyproject(read_sample("pyproject.toml"))
    assert pins and unpinned and note == ""
    assert check.parse_dockerfile(read_sample("Dockerfile"))


def test_action_inputs_unchanged():
    import re
    y = open(os.path.join(ROOT, "action.yml"), encoding="utf-8").read()
    block = y.split("inputs:", 1)[1].split("outputs:", 1)[0]
    names = re.findall(r"^  ([\w-]+):", block, re.M)
    assert names == ["lockfile", "runtime", "warn-within-days", "fail-on"]


# --------------------------------------------------------------------------
# yarn.lock / pnpm-lock.yaml / go.mod / Cargo.lock parsers (v1.2)


def test_parse_yarn_classic_pins():
    pins, flavour, note = check.parse_yarn_lock(read_fixture("yarn-classic.lock"))
    assert flavour == "v1"
    got = {(p["name"], p["version"]) for p in pins}
    assert {("left-pad", "1.3.0"), ("fresh", "0.5.2"), ("@babel/core", "7.24.0")} <= got
    # a git-resolved block has no registry version: it must not be looked up
    assert not any(n == "from-github" for n, _ in got)


def test_parse_yarn_berry_pins():
    pins, flavour, note = check.parse_yarn_lock(read_fixture("yarn-berry.lock"))
    assert flavour == "berry"
    got = {(p["name"], p["version"]) for p in pins}
    assert got == {("left-pad", "1.3.0"), ("fresh", "0.5.2"), ("@babel/core", "7.24.0")}
    # workspace members carry no registry record; their version line is not a pin
    assert not any(n in ("eol-watch-sample", "internal-tool") for n, _ in got)


def test_parse_pnpm_lock_v6():
    pins, note = check.parse_pnpm_lock(read_fixture("pnpm-lock-v6.yaml"))
    got = {(p["name"], p["version"]) for p in pins}
    assert {("left-pad", "1.3.0"), ("fresh", "0.5.2"), ("@babel/core", "7.24.0"),
            ("fsevents", "2.3.3")} <= got
    assert not any(n.startswith("@company") for n, _ in got)  # link: dir dep
    assert len(pins) == len(got)  # snapshots repeat packages; each pin counted once


def test_parse_pnpm_lock_v9():
    pins, note = check.parse_pnpm_lock(read_fixture("pnpm-lock-v9.yaml"))
    got = {(p["name"], p["version"]) for p in pins}
    assert {("left-pad", "1.3.0"), ("fresh", "0.5.2"), ("@babel/core", "7.24.0")} <= got
    assert not any(n == "my-app" for n, _ in got)  # link:. is not a registry pin


def test_parse_go_mod():
    go_version, requires = check.parse_go_mod(read_fixture("go.mod"))
    assert go_version == "1.21"
    mods = {r["module"]: r for r in requires}
    assert mods["github.com/gin-gonic/gin"]["version"] == "v1.9.1"
    assert mods["github.com/gin-gonic/gin"]["indirect"] is False
    assert mods["github.com/bytedance/sonic"]["indirect"] is True
    assert "github.com/google/uuid" in mods      # single-line require
    assert "gopkg.in/yaml.v2" not in mods        # exclude is not a requirement
    assert "golang.org/x/net" not in mods        # replace is not a requirement


def test_parse_cargo_lock_and_registry_filter():
    pins, note = check.parse_cargo_lock(read_fixture("Cargo.lock"))
    got = {(p["name"], p["version"]) for p in pins}
    assert {("bitflags", "1.3.2"), ("bitvec", "0.19.0"), ("libc", "0.2.150")} <= got
    names = {p["name"] for p in check.cratesio_pins(pins)}
    # workspace member (no source) and git dep have no crates.io record: dropped
    assert names == {"bitflags", "bitvec", "libc"}


def test_npm_and_crate_verdicts():
    assert check._npm_verdict({"deprecated": "use x"}) == ("deprecated package", "use x")
    assert check._npm_verdict({"name": "fine"}) is None
    assert check._crate_verdict({"yanked": True, "yanked_reason": "hole"}) \
        == ("yanked package", "version yanked on crates.io: hole")
    assert check._crate_verdict({"yanked": False}) is None


def test_npm_deprecated_offline(monkeypatch):
    def fake(name, version, timeout=15):
        return {"deprecated": "left-pad is deprecated"} if name == "left-pad" else {}
    monkeypatch.setattr(check, "fetch_npm", fake)
    f = check.npm_deprecated([{"name": "left-pad", "version": "1.3.0"},
                              {"name": "fresh", "version": "0.5.2"}], TODAY)
    dep = [x for x in f if x["kind"] == "deprecated package"]
    assert len(dep) == 1 and dep[0]["item"] == "left-pad@1.3.0" and dep[0]["state"] == "past"
    assert not any(x["state"] == "ok" for x in f)  # a finding means no all-clear note

    monkeypatch.setattr(check, "fetch_npm", lambda name, version, timeout=15: {})
    clean = check.npm_deprecated([{"name": "fresh", "version": "0.5.2"}], TODAY)
    assert any(x["state"] == "ok" and "checked" in x["item"] for x in clean)


def test_crates_yanked_offline(monkeypatch):
    def fake(name, version, timeout=15):
        return {"yanked": True, "yanked_reason": "oops"} if name == "bitvec" else {"yanked": False}
    monkeypatch.setattr(check, "fetch_crates", fake)
    f = check.crates_yanked([{"name": "bitvec", "version": "0.19.0"},
                             {"name": "libc", "version": "0.2.150"}], TODAY)
    y = [x for x in f if x["kind"] == "yanked package"]
    assert len(y) == 1 and y[0]["state"] == "past" and "oops" in y[0]["detail"]


def test_registry_unknowns_stay_unknown(monkeypatch):
    def fake(name, version, timeout=15):
        raise urllib.error.HTTPError("https://x", 404, "nope", {}, None)
    monkeypatch.setattr(check, "fetch_npm", fake)
    f = check.npm_deprecated([{"name": "ghost", "version": "0.1.0"}], TODAY)
    assert all(x["state"] == "unknown" for x in f)
    assert not any(x["state"] == "past" for x in f)


def test_analyze_gomod_real_verdict_plus_info_rows(monkeypatch):
    monkeypatch.setattr(check, "fetch_cycles",
                        lambda p: [{"cycle": "1.21", "eol": "2024-08-13"},
                                   {"cycle": "1.23", "eol": "2026-08-12"}])
    go_version, requires = check.parse_go_mod(read_fixture("go.mod"))
    f = check.analyze({}, "", "", 90, TODAY, gomod=(go_version, requires))
    go = [x for x in f if x["kind"].startswith("go ")]
    assert go and go[0]["state"] == "past" and "2024-08-13" in go[0]["detail"]
    info = [x for x in f if x["state"] == "info"]
    assert info and all("no public per-module" in x["detail"] for x in info)
    assert not any(x["state"] == "past" and x["kind"] == "go module" for x in f)


def test_analyze_cargo_notes_skipped_nonregistry_packages(monkeypatch):
    monkeypatch.setattr(check, "fetch_crates",
                        lambda name, version, timeout=15: {"yanked": False})
    pins, _ = check.parse_cargo_lock(read_fixture("Cargo.lock"))
    f = check.analyze({}, "", "", 90, TODAY, cargo_pins=pins)
    assert any("non-crates.io" in x["item"] and x["state"] == "unknown" for x in f)
    assert not any(x["state"] == "past" for x in f)


def test_render_handles_info_state():
    out = check.render([{"kind": "go module", "item": "x@v1", "state": "info",
                         "detail": "listed for reference", "source": "go.mod"}])
    assert "· info" in out


if __name__ == "__main__":
    raise SystemExit("run: python3 -m pytest tests -q")
