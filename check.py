#!/usr/bin/env python3
"""eol-watch: flag end-of-life runtimes and deprecated npm packages.

Reads package-lock.json (lockfileVersion 2 or 3):
  * deprecated packages come from the lockfile's own `deprecated` fields -
    the same deprecation notices npm shows on install. No extra network calls.
  * the runtime cycle (node or python) is checked against the public
    endoflife.date API, with attribution.

Writes a markdown table to $GITHUB_STEP_SUMMARY, counts to $GITHUB_OUTPUT,
and exits per the fail-on input (default: never break your build).
"""
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta

EOL_API = "https://endoflife.date/api/{product}.json"
ATTRIBUTION = "Runtime end-of-life dates provided by endoflife.date"
UA = {"User-Agent": "eol-watch-action/1.0 (github.com/kimoribot/eol-watch-action)"}


def load_lock(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def deprecated_packages(lock):
    """Findings from the lockfile's own deprecated fields (v2/v3 `packages`)."""
    pkgs = lock.get("packages")
    if pkgs is None:
        return []  # lockfileVersion 1 carries no deprecation info - say so, don't guess
    out = []
    for key, meta in pkgs.items():
        if not key.startswith("node_modules/") or not isinstance(meta, dict):
            continue
        msg = meta.get("deprecated")
        if msg:
            name = key[len("node_modules/"):]
            out.append({"name": name, "version": meta.get("version", "?"), "message": msg})
    return sorted(out, key=lambda d: d["name"])


def runtime_from_engines(lock):
    root = lock.get("packages", {}).get("", {})
    engines = root.get("engines") or {}
    if engines.get("node"):
        return "node", engines["node"]
    if engines.get("python"):
        return "python", engines["python"]
    return "", ""


def major_of(spec):
    m = re.search(r"(\d+)(?:\.\d+)*", spec or "")
    return m.group(1) if m else ""


def fetch_cycles(product, timeout=15):
    req = urllib.request.Request(EOL_API.format(product=product), headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def cycle_for(cycles, major):
    for c in cycles:
        if str(c.get("cycle")) == str(major):
            return c
    return None


def eol_status(cycle, today):
    """(state, eol_date) with state in {past, soon, ok, unknown}."""
    eol = cycle.get("eol")
    if eol in (None, False, True):
        return ("unknown", None) if eol is None else ("past", None) if eol is True else ("unknown", None)
    try:
        d = datetime.strptime(str(eol), "%Y-%m-%d").date()
    except ValueError:
        return ("unknown", None)
    if d <= today:
        return ("past", d)
    return ("soon", d)


def analyze(lock, runtime, engines_spec, warn_days, today):
    findings = []
    deps = deprecated_packages(lock)
    v1 = lock.get("lockfileVersion", 0) < 2 and "packages" not in lock
    for d in deps:
        findings.append({"kind": "deprecated package", "item": f"{d['name']}@{d['version']}",
                         "state": "past", "detail": d["message"][:120]})
    if v1:
        findings.append({"kind": "note", "item": "lockfile v1",
                         "state": "unknown",
                         "detail": "no deprecation info in v1 locks; run npm install on npm 7+ to upgrade the lock"})
    product, spec = (runtime or "", engines_spec or "")
    if not product:
        product, spec = runtime_from_engines(lock)
    if product:
        major = major_of(spec)
        try:
            cycles = fetch_cycles(product)
        except (urllib.error.URLError, TimeoutError, OSError):
            findings.append({"kind": "note", "item": f"{product} {spec}", "state": "unknown",
                             "detail": "endoflife.date unreachable right now - no runtime verdict"})
            cycles = None
        if cycles is not None:
            cycle = cycle_for(cycles, major) if major else None
            if cycle is None:
                findings.append({"kind": "note", "item": f"{product} {spec}", "state": "unknown",
                                 "detail": f"no endoflife.date cycle matches '{major or spec}'"})
            else:
                state, d = eol_status(cycle, today)
                if state == "past":
                    findings.append({"kind": f"{product} {major}.x", "item": f"engines: {spec}",
                                     "state": "past",
                                     "detail": f"end of life {d}" + (f" ({(today - d).days} days ago)" if d else "")})
                elif state == "soon" and d <= today + timedelta(days=warn_days):
                    findings.append({"kind": f"{product} {major}.x", "item": f"engines: {spec}",
                                     "state": "soon", "detail": f"end of life {d} (in {(d - today).days} days)"})
                elif state == "unknown":
                    findings.append({"kind": f"{product} {major}.x", "item": f"engines: {spec}",
                                     "state": "unknown", "detail": "no published end-of-life date yet"})
    return findings


def render(findings):
    lines = ["## eol-watch", ""]
    if not findings:
        lines.append("No end-of-life runtimes, no deprecated packages. ✅")
    else:
        lines.append("| Result | Item | Detail |")
        lines.append("| --- | --- | --- |")
        for f in findings:
            mark = {"past": "❌", "soon": "⚠️", "unknown": "ℹ️"}[f["state"]]
            lines.append(f"| {mark} {f['state']} | {f['kind']} `{f['item']}` | {f['detail']} |")
    lines.append("")
    lines.append(f"_{ATTRIBUTION}_")
    return "\n".join(lines)


def main():
    lockfile = os.environ.get("EOLW_LOCKFILE", "package-lock.json")
    runtime = os.environ.get("EOLW_RUNTIME", "")
    fail_on = os.environ.get("EOLW_FAIL_ON", "never")
    try:
        warn_days = int(os.environ.get("EOLW_WARN_DAYS", "90"))
    except ValueError:
        warn_days = 90
    try:
        lock = load_lock(lockfile)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"::error::cannot read {lockfile}: {exc}")
        return 2
    findings = analyze(lock, runtime, "", warn_days, date.today())
    failing = sum(1 for f in findings if f["state"] == "past")
    warnings = sum(1 for f in findings if f["state"] == "soon")
    text = render(findings)
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(text + "\n")
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"failing={failing}\nwarnings={warnings}\n")
    if fail_on == "error" and failing:
        return 1
    if fail_on == "warning" and (failing or warnings):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
