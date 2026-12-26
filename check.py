#!/usr/bin/env python3
"""eol-watch: flag end-of-life runtimes, base images and deprecated packages.

npm (`package-lock.json`, lockfileVersion 2 or 3):
  * deprecated packages come from the lockfile's own `deprecated` fields -
    the same deprecation notices npm shows on install. No extra network calls.

Python (`poetry.lock`, `pyproject.toml`, `uv.lock`):
  * each pinned dependency is looked up on the public PyPI JSON API and flagged
    when that exact release is yanked or the project carries a deprecation
    classifier. A missing release or no network is reported as "unknown", never
    guessed at.

Dockerfile (`Dockerfile` next to the lockfile, or point `lockfile` at one):
  * `FROM <image>:<tag>` lines for well-known official images are matched
    against endoflife.date cycles. Anything we can't match is skipped silently.

The runtime cycle (node or python) is checked against the public
endoflife.date API, with attribution.

Writes markdown tables to $GITHUB_STEP_SUMMARY, counts to $GITHUB_OUTPUT,
and exits per the fail-on input (default: never break your build).
"""
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

try:  # Python 3.11+; TOML lockfiles need it, everything else does not
    import tomllib
except ImportError:  # pragma: no cover - runner-dependent
    tomllib = None

EOL_API = "https://endoflife.date/api/{product}.json"
PYPI_API = "https://pypi.org/pypi/{name}/{version}/json"
ATTRIBUTION = ("Runtime and base-image end-of-life dates provided by endoflife.date; "
               "package status from PyPI (pypi.org)")
UA = {"User-Agent": "eol-watch-action/1.0 (github.com/kimoribot/eol-watch-action)"}

# Cap PyPI lookups per run so a huge lockfile can't stall a CI job. When a
# lockfile has more pins than this, the summary says so instead of going quiet.
MAX_PYPI_LOOKUPS = 100

# Docker Hub *official* image -> endoflife.date product. Anything else (private
# registries, org-scoped images) is skipped: we have no basis for a verdict.
DOCKER_PRODUCTS = {
    "node": "node",
    "python": "python",
    "ruby": "ruby",
    "php": "php",
    "golang": "go",
    "debian": "debian",
    "ubuntu": "ubuntu",
    "alpine": "alpine",
}

# Lockfile kinds we read as Python (see lockfile_kind).
PYTHON_KINDS = ("poetry", "uv", "pyproject")


def load_lock(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def lockfile_kind(path):
    """What kind of lockfile is this, judged by filename (per the `lockfile` input)."""
    base = os.path.basename(path or "").lower()
    if base == "package-lock.json":
        return "npm"
    if base == "poetry.lock":
        return "poetry"
    if base == "uv.lock":
        return "uv"
    if base == "pyproject.toml":
        return "pyproject"
    if base == "dockerfile" or base.startswith("dockerfile.") or base.endswith(".dockerfile"):
        return "dockerfile"
    return ""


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


def fetch_pypi(name, version, timeout=15):
    """Public PyPI JSON API for one exact release (yank status is per-release)."""
    url = PYPI_API.format(name=urllib.parse.quote(name, safe=""),
                          version=urllib.parse.quote(version, safe=""))
    req = urllib.request.Request(url, headers=UA)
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


def _load_toml(text, what):
    """Parse TOML, or return (None, honest-note) when tomllib is missing/broken."""
    if tomllib is None:
        return None, f"{what} is TOML; reading it needs Python 3.11+ (tomllib) - no verdict"
    try:
        return tomllib.loads(text), ""
    except Exception as exc:  # noqa: BLE001 - tomllib.TOMLDecodeError and wrappers
        return None, f"{what} could not be parsed as TOML ({type(exc).__name__}) - no verdict"


def _pins(data):
    """Normalise [{name, version}] entries from poetry.lock / uv.lock `[[package]]`."""
    out = []
    for pkg in data.get("package") or []:
        if not isinstance(pkg, dict):
            continue
        name, version = str(pkg.get("name") or ""), str(pkg.get("version") or "")
        if name and version:
            out.append({"name": name, "version": version})
    return out


def parse_poetry_lock(text):
    """Pinned [{name, version}] from a poetry.lock. Returns (pins, note)."""
    data, note = _load_toml(text, "poetry.lock")
    if data is None:
        return [], note
    return _pins(data), ""


def parse_uv_lock(text):
    """Pinned [{name, version}] from a uv.lock. Returns (pins, note)."""
    data, note = _load_toml(text, "uv.lock")
    if data is None:
        return [], note
    return _pins(data), ""


def parse_python_lockfile(path):
    """Read a Python lockfile by filename. Returns (pins, unpinned_count, note)."""
    base = os.path.basename(path or "").lower()
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError as exc:
        return [], 0, f"cannot read {path}: {exc}"
    if base == "poetry.lock":
        pins, note = parse_poetry_lock(text)
        return pins, 0, note
    if base == "uv.lock":
        pins, note = parse_uv_lock(text)
        return pins, 0, note
    if base == "pyproject.toml":
        return parse_pyproject(text)
    return [], 0, f"{path}: not a lockfile eol-watch knows (poetry.lock, uv.lock, pyproject.toml)"


def _specifier_pin(spec):
    """Exact version from a version specifier, else '' (never guess one).

    Accepts `==1.2.3` (PEP-440) and a bare `1.2.3` (how poetry pins). Ranges
    (`^2.0`, `>=1`, `~3.11`) are not pins and return ''.
    """
    spec = (spec or "").split(";")[0].strip()
    m = re.match(r"^==\s*v?([0-9][^\s,]*)$", spec)
    if m:
        return m.group(1)
    m = re.match(r"^v?([0-9][^\s,]*)$", spec)
    return m.group(1) if m else ""


def _dep_table(table):
    """{name: exact pin} plus how many entries aren't pinned exactly."""
    pins, unpinned = {}, 0
    for name, value in (table or {}).items():
        if isinstance(value, dict):
            spec = value.get("version", "")
        elif isinstance(value, str):
            spec = value
        else:
            continue
        pin = _specifier_pin(spec)
        if pin:
            pins[name] = pin
        else:
            unpinned += 1
    return pins, unpinned


def _requirement_pin(spec):
    """(name, exact pin or '') from a PEP-508 requirement string."""
    name, _, rest = str(spec).partition("==")
    name = re.split(r"[<>=!~\[;@\s]", name.strip())[0]
    return name, (_specifier_pin("==" + rest) if rest else "")


def parse_pyproject(text):
    """Exact pins from a pyproject.toml (poetry + PEP-621 dependency tables).

    Returns (pins, unpinned_count, note). Range specifiers are counted, never
    guessed at: pyproject declares requirements, lockfiles hold resolved
    versions, so an unpinned count is the honest statement of what we skipped.
    """
    data, note = _load_toml(text, "pyproject.toml")
    if data is None:
        return [], 0, note
    pins, unpinned = {}, 0

    def add(name, pin):
        nonlocal unpinned
        if name and pin:
            pins[name] = pin
        elif name:
            unpinned += 1

    tool = data.get("tool") or {}
    poetry = tool.get("poetry") or {}
    main_deps = {k: v for k, v in (poetry.get("dependencies") or {}).items()
                 if k.lower() != "python"}  # the interpreter itself is not a package
    table, skipped = _dep_table(main_deps)
    pins.update(table)
    unpinned += skipped
    for group in (poetry.get("group") or {}).values():
        if isinstance(group, dict):
            table, skipped = _dep_table(group.get("dependencies"))
            pins.update(table)
            unpinned += skipped
    project = data.get("project") or {}
    for spec in project.get("dependencies") or []:
        name, pin = _requirement_pin(spec)
        add(name, pin)
    for reqs in (project.get("optional-dependencies") or {}).values():
        for spec in reqs or []:
            name, pin = _requirement_pin(spec)
            add(name, pin)
    for reqs in (data.get("dependency-groups") or {}).values():
        for spec in reqs or []:
            if isinstance(spec, str):
                name, pin = _requirement_pin(spec)
                add(name, pin)
    return [{"name": n, "version": v} for n, v in sorted(pins.items())], unpinned, ""


def pypi_deprecation(data):
    """Deprecation classifier PyPI itself uses, or ''. 'Private ::' is excluded."""
    for classifier in ((data or {}).get("info") or {}).get("classifiers") or []:
        text = str(classifier)
        if text.startswith("Private ::"):
            continue
        if text.rsplit(" :: ", 1)[-1].strip() == "Deprecated":
            return text
    return ""


def pypi_yanked(data):
    """(yanked, reason) for the exact release the JSON describes."""
    data = data or {}
    info = data.get("info") or {}
    reason = info.get("yanked_reason") or data.get("yanked_reason") or ""
    yanked = bool(info.get("yanked")) or bool(data.get("yanked"))
    for url in data.get("urls") or []:
        if isinstance(url, dict) and url.get("yanked"):
            yanked = True
            reason = reason or str(url.get("yanked_reason") or "")
    return yanked, reason


def check_python_packages(deps, today, max_lookups=MAX_PYPI_LOOKUPS):
    """PyPI verdicts for pinned Python dependencies. Unknown stays unknown."""
    findings = []
    unique = {}
    for dep in deps:
        unique[(dep["name"].lower(), dep["version"])] = dep
    ordered = [unique[key] for key in sorted(unique)]
    if len(ordered) > max_lookups:
        findings.append({"kind": "note", "item": "PyPI lookup limit", "state": "unknown",
                         "detail": f"{len(ordered)} pins in the lockfile, only the first "
                                   f"{max_lookups} were looked up on pypi.org"})
    checked = 0
    for dep in ordered[:max_lookups]:
        name, version = dep["name"], dep["version"]
        try:
            data = fetch_pypi(name, version)
        except urllib.error.HTTPError as exc:
            why = ("no such release on pypi.org" if exc.code == 404
                   else f"pypi.org returned HTTP {exc.code} - no verdict")
            findings.append({"kind": "unknown package", "item": f"{name}=={version}",
                             "state": "unknown", "detail": why,
                             "version": version, "eol": None, "source": "pypi.org"})
            continue
        except (urllib.error.URLError, TimeoutError, OSError):
            findings.append({"kind": "note", "item": "pypi.org", "state": "unknown",
                             "detail": "pypi.org unreachable right now - no package verdicts"})
            return findings
        checked += 1
        yanked, reason = pypi_yanked(data)
        if yanked:
            findings.append({"kind": "yanked package", "item": f"{name}=={version}", "state": "past",
                             "detail": ("release yanked: " + reason)[:120] if reason
                                       else "release yanked on pypi.org",
                             "version": version, "eol": None, "source": "pypi.org"})
            continue
        classifier = pypi_deprecation(data)
        if classifier:
            findings.append({"kind": "deprecated package", "item": f"{name}=={version}",
                             "state": "past", "detail": f"PyPI classifier: {classifier}",
                             "version": version, "eol": None, "source": "pypi.org"})
    if checked and not any(f["state"] == "past" for f in findings):
        findings.append({"kind": "note", "item": f"{checked} Python packages checked", "state": "ok",
                         "detail": "no yanked or deprecated releases on pypi.org"})
    return findings


def parse_dockerfile(text):
    """`FROM image:tag` bases, one per stage. Build-arg and digest refs are dropped.

    Returns [{image, tag}] in file order, duplicates collapsed.
    """
    bases, seen, pending = [], set(), ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            if not line:
                pending = ""
            continue
        if line.endswith("\\"):
            pending += line[:-1].strip() + " "
            continue
        line, pending = (pending + line).strip(), ""
        parts = line.split()
        if parts[0].lower() != "from" or len(parts) < 2:
            continue
        args = parts[1:]
        if len(args) >= 3 and args[-2].upper() == "AS":
            args = args[:-2]
        ref = next((a for a in reversed(args) if not a.startswith("--")), "")
        if not ref or "$" in ref or "@" in ref or ":" not in ref.rsplit("/", 1)[-1]:
            continue  # build-arg driven, digest-pinned or untagged: no tag to match
        name, tag = ref.rsplit(":", 1)
        name = name.lower()
        for prefix in ("docker.io/", "library/"):
            if name.startswith(prefix):
                name = name[len(prefix):]
        if name not in DOCKER_PRODUCTS or not tag:
            continue
        if (name, tag) in seen:
            continue
        seen.add((name, tag))
        bases.append({"image": name, "tag": tag})
    return bases


def tag_cycle_candidates(tag):
    """Plausible endoflife.date cycle ids from an image tag, best guess first.

    '20-alpine3.19' -> ['20'], '3.12.1-slim' -> ['3.12.1', '3.12', '3'].
    """
    head = re.split(r"[-_+]", tag.strip().lower())[0]
    parts = [p for p in re.split(r"[./]", head) if p.isdigit()]
    return [".".join(parts[:n]) for n in range(min(len(parts), 3), 0, -1)]


def match_cycle(cycles, tag):
    """(cycle, cycle_id) for an image tag, or (None, '') when nothing matches.

    Numeric prefixes first, then a Debian/Ubuntu codename ('bookworm-slim').
    """
    for candidate in tag_cycle_candidates(tag):
        cycle = cycle_for(cycles, candidate)
        if cycle is not None:
            return cycle, candidate
    head = re.split(r"[-_+]", tag.strip().lower())[0]
    if head and not head[0].isdigit():
        for c in cycles:
            codename = str(c.get("codename") or "").strip().lower()
            if codename and codename == head:
                return c, str(c.get("cycle"))
    return None, ""


def check_dockerfile_bases(bases, today, warn_days):
    """endoflife.date verdicts for Docker base images. Unmatchable = skipped."""
    findings = []
    by_image = {}
    for base in bases:
        by_image.setdefault(base["image"], []).append(base)
    for image, entries in by_image.items():
        product = DOCKER_PRODUCTS[image]  # golang -> go on endoflife.date
        try:
            cycles = fetch_cycles(product)
        except (urllib.error.URLError, TimeoutError, OSError):
            findings.append({"kind": "note", "item": f"{image} base images", "state": "unknown",
                             "detail": "endoflife.date unreachable right now - no base-image verdict"})
            continue
        if not isinstance(cycles, list):
            continue
        for base in entries:
            cycle, _cycle_id = match_cycle(cycles, base["tag"])
            if cycle is None:
                continue  # unknown tag shape: skip silently, a guess would be noise
            state, d = eol_status(cycle, today)
            detail = _eol_detail(state, d, today, warn_days)
            if detail is None:
                continue  # supported, or EOL further out than warn-within-days
            findings.append({"kind": f"{image} base image", "item": f"{base['image']}:{base['tag']}",
                             "state": state, "version": base["tag"], "eol": d,
                             "detail": detail, "source": "endoflife.date"})
    return findings


def _eol_detail(state, d, today, warn_days):
    """Detail line for a past/soon EOL verdict, or None if not reportable."""
    if state == "past":
        return f"end of life {d or 'announced, no date published'}" + \
               (f" ({(today - d).days} days ago)" if d else "")
    if state == "soon":
        if d > today + timedelta(days=warn_days):
            return None
        return f"end of life {d} (in {(d - today).days} days)"
    return None


def _days_left(finding, today):
    d = finding.get("eol")
    return None if not d else (d - today).days


def analyze(lock, runtime, engines_spec, warn_days, today, python_deps=None,
            python_unpinned=0, docker_bases=None, lockfile=""):
    findings = []
    kind = lockfile_kind(lockfile)
    if kind in ("", "npm"):
        deps = deprecated_packages(lock)
        v1 = lock.get("lockfileVersion", 0) < 2 and "packages" not in lock
        for d in deps:
            findings.append({"kind": "deprecated package", "item": f"{d['name']}@{d['version']}",
                             "state": "past", "detail": d["message"][:120],
                             "version": d["version"], "eol": None, "source": "package-lock.json"})
        if v1:
            findings.append({"kind": "note", "item": "lockfile v1", "state": "unknown",
                             "detail": "no deprecation info in v1 locks; "
                                       "run npm install on npm 7+ to upgrade the lock"})
    if python_deps is not None:
        if python_unpinned:
            findings.append({"kind": "note", "item": f"{python_unpinned} unpinned dependencies",
                             "state": "unknown",
                             "detail": "version ranges in pyproject.toml are not resolved versions; "
                                       "point `lockfile` at poetry.lock or uv.lock to check them"})
        if python_deps:
            findings.extend(check_python_packages(python_deps, today))
    if docker_bases:
        findings.extend(check_dockerfile_bases(docker_bases, today, warn_days))
    if kind in ("", "npm") or runtime:
        findings.extend(_runtime_findings(lock, runtime, engines_spec, warn_days, today))
    return findings


def _runtime_findings(lock, runtime, engines_spec, warn_days, today):
    findings = []
    product, spec = (runtime or "", engines_spec or "")
    if not product:
        product, spec = runtime_from_engines(lock)
    if not product:
        return findings
    major = major_of(spec)
    try:
        cycles = fetch_cycles(product)
    except (urllib.error.URLError, TimeoutError, OSError):
        findings.append({"kind": "note", "item": f"{product} {spec}", "state": "unknown",
                         "detail": "endoflife.date unreachable right now - no runtime verdict"})
        return findings
    if not isinstance(cycles, list):
        return findings
    cycle = cycle_for(cycles, major) if major else None
    if cycle is None:
        findings.append({"kind": "note", "item": f"{product} {spec}", "state": "unknown",
                         "detail": f"no endoflife.date cycle matches '{major or spec}'"})
        return findings
    state, d = eol_status(cycle, today)
    base = {"kind": f"{product} {major}.x", "item": f"engines: {spec}", "version": major,
            "eol": d, "source": "endoflife.date"}
    if state == "past":
        findings.append({**base, "state": "past",
                         "detail": f"end of life {d}" + (f" ({(today - d).days} days ago)" if d else "")})
    elif state == "soon" and d <= today + timedelta(days=warn_days):
        findings.append({**base, "state": "soon",
                         "detail": f"end of life {d} (in {(d - today).days} days)"})
    elif state == "unknown":
        findings.append({**base, "state": "unknown", "detail": "no published end-of-life date yet"})
    return findings


def _cell(text):
    """Keep one finding on one markdown table row."""
    return str(text).replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()


def render(findings, today=None):
    today = today or date.today()
    lines = ["## eol-watch", ""]
    if not findings:
        lines.append("No end-of-life runtimes, no deprecated packages. ✅")
    else:
        lines.append("| Result | Item | Detail |")
        lines.append("| --- | --- | --- |")
        for f in findings:
            mark = {"past": "❌", "soon": "⚠️", "unknown": "ℹ️", "ok": "✅"}[f["state"]]
            lines.append(f"| {mark} {f['state']} | {_cell(f['kind'])} `{_cell(f['item'])}` "
                         f"| {_cell(f['detail'])} |")
    detail = [f for f in findings if f.get("source")]
    if detail:
        lines.append("")
        lines.append("| Dependency | Version | Status | EOL date | Days left | Source |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for f in detail:
            eol = f.get("eol")
            days = _days_left(f, today)
            days_text = "—" if days is None else (f"past ({-days}d)" if days <= 0 else str(days))
            lines.append("| {} | {} | {} | {} | {} | {} |".format(
                _cell(f["kind"]), _cell(f.get("version") or "—"), f["state"],
                _cell(eol if eol else "—"), days_text, _cell(f["source"])))
    lines.append("")
    lines.append(f"_{ATTRIBUTION}_")
    return "\n".join(lines)


def main():
    lockfile = os.environ.get("EOLW_LOCKFILE", "package-lock.json")
    runtime = os.environ.get("EOLW_RUNTIME", "")
    fail_on = os.environ.get("EOLW_FAIL_ON", "never")
    try:
        warn_days = max(0, int(os.environ.get("EOLW_WARN_DAYS", "90")))
    except ValueError:
        warn_days = 90

    kind = lockfile_kind(lockfile)
    lock, notes = {}, []
    python_deps, python_unpinned, docker_bases = None, 0, []

    if kind == "dockerfile":
        try:
            with open(lockfile, encoding="utf-8") as f:
                docker_bases = parse_dockerfile(f.read())
        except OSError as exc:
            print(f"::error::cannot read {lockfile}: {exc}")
            return 2
    else:
        if kind in PYTHON_KINDS:
            python_deps, python_unpinned, note = parse_python_lockfile(lockfile)
            if note:
                notes.append(note)
        else:
            try:
                lock = load_lock(lockfile)
            except (OSError, json.JSONDecodeError) as exc:
                print(f"::error::cannot read {lockfile}: {exc}")
                return 2
            if not kind:
                # Unrecognised filename that parsed as JSON: treat as npm, say so.
                notes.append(f"{lockfile}: unknown lockfile type; read it as package-lock.json")
        # A Dockerfile beside the lockfile is checked too, without being asked.
        docker = os.path.join(os.path.dirname(lockfile) or ".", "Dockerfile")
        if os.path.isfile(docker):
            try:
                with open(docker, encoding="utf-8") as f:
                    docker_bases = parse_dockerfile(f.read())
            except OSError:
                docker_bases = []

    findings = [{"kind": "note", "item": "lockfile", "state": "unknown", "detail": note}
                for note in notes]
    findings += analyze(lock, runtime, "", warn_days, date.today(), python_deps=python_deps,
                        python_unpinned=python_unpinned, docker_bases=docker_bases,
                        lockfile=lockfile)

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
