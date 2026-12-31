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


# ---------------------------------------------------------------------------
# runtime EOL checks: Node.js and Python (v1.4)
#
# endoflife.date's real answers for the cycles these tests name, so the fixtures
# say the same thing the live API would. No test here touches the network.

RUNTIME_CYCLES = {
    "node": [
        {"cycle": "18", "eol": "2025-04-30"},     # long past
        {"cycle": "20", "eol": "2026-04-30"},     # just past
        {"cycle": "22", "eol": "2027-04-30"},     # ~4 months out from TODAY
        {"cycle": "24", "eol": "2028-04-30"},     # comfortably supported
        {"cycle": "25", "eol": False},            # in support, no date yet
    ],
    "python": [
        {"cycle": "3.8", "eol": "2024-10-07"},    # long past
        {"cycle": "3.9", "eol": "2026-10-31"},    # just past
        {"cycle": "3.12", "eol": "2028-10-02"},   # comfortably supported
        {"cycle": "3.14", "eol": False},          # in support, no date yet
    ],
}


def stub_cycles(monkeypatch):
    """Stand in for endoflife.date, and count what was actually asked."""
    asked = []

    def fake(product, timeout=15):
        asked.append(product)
        return RUNTIME_CYCLES[product]
    monkeypatch.setattr(check, "fetch_cycles", fake)
    return asked


def make_repo(tmp, files):
    """Write {name: contents} into a throwaway repo dir and return that dir."""
    for name, contents in files.items():
        path = os.path.join(tmp, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(contents)
    return tmp


def npm_lock(engines_node=None):
    root = {"name": "demo"}
    if engines_node:
        root["engines"] = {"node": engines_node}
    return {"lockfileVersion": 3, "packages": {"": root}}


def test_node_plain_versions_are_exact():
    for spec in ("18", "18.x", "18.19.0", "v18", "=18", "18.19"):
        cycle, caveat = check.node_cycle_of(spec)
        assert cycle == "18", spec
        assert caveat == "", spec  # an exact version needs no caveat


def test_node_ranges_are_checked_at_the_lower_bound():
    cycle, caveat = check.node_cycle_of(">=18")
    assert cycle == "18" and "lower bound" in caveat
    cycle, caveat = check.node_cycle_of("^22.0.0")
    assert cycle == "22" and caveat == ""  # ^22.0.0 cannot run outside 22.x
    cycle, caveat = check.node_cycle_of("~20.1.2")
    assert cycle == "20" and caveat == ""
    cycle, caveat = check.node_cycle_of(">=18 <19")
    assert cycle == "18" and caveat == ""  # the range cannot leave 18.x
    cycle, caveat = check.node_cycle_of(">=14 <16 || >=18")
    assert cycle == "14" and "lower bound" in caveat  # a union runs as low as its lowest arm
    cycle, caveat = check.node_cycle_of("16 - 18")
    assert cycle == "16" and "lower bound" in caveat


def test_node_specs_that_cannot_be_named_stay_unknown():
    assert check.node_cycle_of("lts/*")[0] == ""
    assert "LTS" in check.node_cycle_of("lts/*")[1]
    assert check.node_cycle_of("lts/hydrogen") == ("18", "'lts/hydrogen' is Node 18")
    assert check.node_cycle_of("lts/iron")[0] == "20"
    # a codename we don't know is unknown, not a guess at the newest LTS
    assert check.node_cycle_of("lts/nautilus")[0] == ""
    assert check.node_cycle_of("<20")[0] == "" and "no lower bound" in check.node_cycle_of("<20")[1]
    for garbage in ("garbage", "lts/-1", ">=18 <19.0.0-rc", "*", ""):
        assert check.node_cycle_of(garbage)[0] == "", garbage


def test_python_requires_python_specifiers():
    assert check.python_cycle_of(">=3.9") == ("3.9", "'>=3.9' is checked at its lower bound, 3.9")
    assert check.python_cycle_of(">=3.9,<3.13")[0] == "3.9"
    assert check.python_cycle_of("==3.12.1") == ("3.12", "")
    assert check.python_cycle_of("3.12") == ("3.12", "")        # how .python-version pins
    assert check.python_cycle_of("3.12.1") == ("3.12", "")
    assert check.python_cycle_of("~=3.9") == ("3.9", "")        # ~=3.9 is >=3.9,<3.10
    assert check.python_cycle_of(">=3.9 <4.0")[0] == "3.9"


def test_python_specs_that_cannot_be_named_stay_unknown():
    # endoflife.date's Python cycles are major.minor, so ">=3" names nothing
    assert check.python_cycle_of(">=3")[0] == ""
    assert check.python_cycle_of("3.*")[0] == ""
    assert check.python_cycle_of("!=3.9.5")[0] == ""
    assert check.python_cycle_of(">=2.7, !=3.0.*")[0] == ""
    assert check.python_cycle_of("<3.13")[0] == ""
    for garbage in ("garbage", "", ">=3.9,<<3.13", "===3.12"):
        assert check.python_cycle_of(garbage)[0] == "", garbage


def test_node18_is_past_and_node22_is_not(monkeypatch):
    stub_cycles(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp, {".nvmrc": "18\n"})
        f = check.analyze(npm_lock(), "", "", 60, TODAY, lockfile=os.path.join(repo, "package-lock.json"))
        row = [x for x in f if x["kind"] == "node 18.x"][0]
        assert row["state"] == "past"
        assert row["eol"] == date(2025, 4, 30)
        assert row["source"] == "endoflife.date"
        assert "end of life 2025-04-30 (603 days ago)" in row["detail"]
        assert row["item"] == ".nvmrc: 18"  # the verdict cites the file it came from

    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp, {".nvmrc": "22\n"})
        f = check.analyze(npm_lock(), "", "", 60, TODAY, lockfile=os.path.join(repo, "package-lock.json"))
        assert not [x for x in f if x["state"] in ("past", "soon")]  # 22 is fine, so nothing to say
        f_soon = check.analyze({}, "", "", 200, TODAY, lockfile=os.path.join(repo, "package-lock.json"))
        soon = [x for x in f_soon if x["state"] == "soon"][0]
        assert soon["kind"] == "node 22.x" and "in 127 days" in soon["detail"]


def test_python38_is_past_and_python312_is_not(monkeypatch):
    stub_cycles(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp, {".python-version": "3.8\n"})
        f = check.analyze(npm_lock(), "", "", 60, TODAY, lockfile=os.path.join(repo, "pyproject.toml"))
        row = [x for x in f if x["kind"] == "python 3.8"][0]
        assert row["state"] == "past" and row["eol"] == date(2024, 10, 7)
        assert row["source"] == "endoflife.date"

    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp, {".python-version": "3.12\n"})
        f = check.analyze(npm_lock(), "", "", 60, TODAY, lockfile=os.path.join(repo, "pyproject.toml"))
        assert not [x for x in f if x["state"] in ("past", "soon")]


def test_runtime_verdicts_land_in_the_summary_table(monkeypatch):
    stub_cycles(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp, {".nvmrc": "18\n", ".python-version": "3.8\n"})
        f = check.analyze(npm_lock(), "", "", 60, TODAY, lockfile=os.path.join(repo, "package-lock.json"))
        text = check.render(f, TODAY)
        assert "| Dependency | Version | Status | EOL date | Days left | Source |" in text
        node_row = [l for l in text.splitlines() if l.startswith("| node 18.x ")][0]
        assert "2025-04-30" in node_row and "past (603d)" in node_row and "endoflife.date" in node_row
        py_row = [l for l in text.splitlines() if l.startswith("| python 3.8 ")][0]
        assert "2024-10-07" in py_row and "endoflife.date" in py_row
        assert "endoflife.date" in text  # attribution line, as every other check


def test_exact_pin_file_beats_a_weaker_declaration(monkeypatch):
    stub_cycles(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        # .nvmrc says 18, package.json engines says >=22: the exact pin wins, and
        # the disagreement is shown rather than dropped.
        repo = make_repo(tmp, {".nvmrc": "18\n",
                               "package.json": json.dumps({"engines": {"node": ">=22"}})})
        f = check.analyze(npm_lock(), "", "", 60, TODAY,
                          lockfile=os.path.join(repo, "package-lock.json"))
        verdicts = [x for x in f if x.get("source") == "endoflife.date"]
        assert len(verdicts) == 1 and verdicts[0]["kind"] == "node 18.x"
        assert verdicts[0]["item"] == ".nvmrc: 18"
        also = [x for x in f if x["state"] == "info"]
        assert also and ">=22" in also[0]["detail"] and "package.json engines.node" in also[0]["item"]


def test_engines_field_is_read_when_there_is_no_pin_file(monkeypatch):
    stub_cycles(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp, {"package.json": json.dumps({"engines": {"node": ">=18 <19"}})})
        f = check.analyze(npm_lock(), "", "", 60, TODAY, lockfile=os.path.join(repo, "package-lock.json"))
        row = [x for x in f if x["kind"] == "node 18.x"][0]
        assert row["state"] == "past" and row["item"] == "package.json engines.node: >=18 <19"
        assert "lower bound" not in row["detail"]  # >=18 <19 cannot leave 18.x, so no caveat


def test_pyproject_requires_python_is_the_python_declaration(monkeypatch):
    stub_cycles(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp, {"pyproject.toml": '[project]\nname = "x"\nrequires-python = ">=3.8"\n'})
        f = check.analyze(npm_lock(), "", "", 60, TODAY, lockfile=os.path.join(repo, "pyproject.toml"))
        row = [x for x in f if x["kind"] == "python 3.8"][0]
        assert row["state"] == "past"
        assert row["item"] == 'pyproject.toml requires-python: >=3.8'
        assert "lower bound" in row["detail"]


def test_a_spec_we_cannot_read_is_reported_as_unknown(monkeypatch):
    asked = stub_cycles(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp, {"package.json": json.dumps({"engines": {"node": "lts/*"}})})
        f = check.analyze(npm_lock(), "", "", 60, TODAY, lockfile=os.path.join(repo, "package-lock.json"))
        unknown = [x for x in f if x["state"] == "unknown"]
        assert unknown and "lts/*" in unknown[0]["detail"]
        assert not any(x["state"] == "past" for x in f)  # unknown is never a guess
        assert asked == []  # nothing nameable, so endoflife.date was not even asked


def test_garbage_version_is_unknown_not_a_crash(monkeypatch):
    stub_cycles(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp, {".nvmrc": "not-a-version\n"})
        f = check.analyze(npm_lock(), "", "", 60, TODAY, lockfile=os.path.join(repo, "package-lock.json"))
        assert all(x["state"] == "unknown" for x in f)
        assert not any(x["state"] in ("past", "soon") for x in f)


def test_offline_fallback_says_could_not_check(monkeypatch):
    def boom(product, timeout=15):
        raise urllib.error.URLError("no network")
    monkeypatch.setattr(check, "fetch_cycles", boom)
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp, {".nvmrc": "18\n", ".python-version": "3.8\n"})
        f = check.analyze(npm_lock(), "", "", 60, TODAY, lockfile=os.path.join(repo, "package-lock.json"))
        assert f and all(x["state"] == "unknown" for x in f)
        assert all("could not check (network)" in x["detail"] for x in f)
        assert not any(x["state"] in ("past", "soon") for x in f)  # offline never fails a build


def test_cycles_are_looked_up_once_per_run(monkeypatch):
    asked = stub_cycles(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp, {".nvmrc": "18\n", ".python-version": "3.8\n"})
        check.analyze(npm_lock(), "", "", 60, TODAY, lockfile=os.path.join(repo, "package-lock.json"))
        assert asked == ["node", "python"]  # two products, one lookup each


def test_runtime_lookup_cap_is_stated_not_silent(monkeypatch):
    asked = stub_cycles(monkeypatch)
    monkeypatch.setattr(check, "MAX_RUNTIME_LOOKUPS", 0)  # pretend the cap is already spent
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp, {".nvmrc": "18\n"})
        f = check.analyze(npm_lock(), "", "", 60, TODAY, lockfile=os.path.join(repo, "package-lock.json"))
        assert asked == []
        assert f and f[0]["state"] == "unknown" and "lookups" in f[0]["detail"]


def test_a_repo_that_declares_nothing_gets_no_runtime_rows(monkeypatch):
    asked = stub_cycles(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp, {"package.json": json.dumps({"name": "no-engines"})})
        f = check.analyze(npm_lock(), "", "", 60, TODAY, lockfile=os.path.join(repo, "package-lock.json"))
        assert f == [] and asked == []  # no basis for a verdict means no row at all


def test_runtime_input_with_nothing_to_read_says_so(monkeypatch):
    stub_cycles(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp, {"package.json": "{}"})
        f = check.analyze(npm_lock(), "python", "", 60, TODAY, lockfile=os.path.join(repo, "package-lock.json"))
        assert len(f) == 1 and f[0]["state"] == "unknown" and "nothing in this repo declares" in f[0]["detail"]


def test_version_file_with_several_versions_says_so(monkeypatch):
    stub_cycles(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp, {".python-version": "3.13.1\n3.12.7\n"})
        f = check.analyze(npm_lock(), "", "", 60, TODAY, lockfile=os.path.join(repo, "pyproject.toml"))
        note = [x for x in f if x["kind"] == "note" and "lists 2 versions" in x["detail"]]
        assert note and note[0]["state"] == "unknown"
        assert not [x for x in f if x["state"] in ("past", "soon")]  # 3.13/3.12 are both fine


def test_read_version_file_tolerates_junk():
    with tempfile.TemporaryDirectory() as tmp:
        assert check.read_version_file(os.path.join(tmp, ".nvmrc")) == ("", "")  # absent is not an error
        path = os.path.join(tmp, ".nvmrc")
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n# a comment\n\n  20.11.1  \n")
        assert check.read_version_file(path) == ("20.11.1", "")


def test_main_runs_the_runtime_check(monkeypatch):
    stub_cycles(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp, {".nvmrc": "18\n",
                               "package-lock.json": json.dumps({"lockfileVersion": 3,
                                                                "packages": {"": {"name": "d"}}})})
        summary, outputs = os.path.join(tmp, "s.md"), os.path.join(tmp, "o.txt")
        monkeypatch.setenv("EOLW_LOCKFILE", os.path.join(repo, "package-lock.json"))
        monkeypatch.setenv("EOLW_RUNTIME", "")
        monkeypatch.setenv("EOLW_WARN_DAYS", "60")
        monkeypatch.setenv("EOLW_FAIL_ON", "never")
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", summary)
        monkeypatch.setenv("GITHUB_OUTPUT", outputs)
        assert check.main() == 0  # fail-on never: a past-EOL runtime must not break the build
        text = open(summary, encoding="utf-8").read()
        assert "node 18.x" in text and "2025-04-30" in text and "endoflife.date" in text
        assert "failing=1" in open(outputs, encoding="utf-8").read()

        monkeypatch.setenv("EOLW_FAIL_ON", "error")
        assert check.main() == 1  # and it can fail the job when asked to


def test_main_offline_never_breaks_the_build(monkeypatch):
    def boom(product, timeout=15):
        raise OSError("no network")
    monkeypatch.setattr(check, "fetch_cycles", boom)
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp, {".nvmrc": "18\n",
                               "package.json": json.dumps({"engines": {"node": ">=18"}})})
        summary = os.path.join(tmp, "s.md")
        monkeypatch.setenv("EOLW_LOCKFILE", os.path.join(repo, "package.json"))
        monkeypatch.setenv("EOLW_RUNTIME", "")
        monkeypatch.setenv("EOLW_WARN_DAYS", "60")
        monkeypatch.setenv("EOLW_FAIL_ON", "error")
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", summary)
        monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
        assert check.main() == 0  # unknown is not a finding we can fail on
        assert "could not check (network)" in open(summary, encoding="utf-8").read()


if __name__ == "__main__":
    raise SystemExit("run: python3 -m pytest tests -q")
