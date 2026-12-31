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

Other lockfiles (`yarn.lock`, `pnpm-lock.yaml`, `go.mod`, `Cargo.lock`):
  * yarn and pnpm locks resolve to ordinary npm packages, so their pins go
    through the same npm registry deprecation lookup whichever flavour of lock
    you have. Yarn v1 classic and Yarn Berry (`__metadata:`) are detected from
    the file itself.
  * Cargo.lock pins are looked up on the public crates.io API and flagged when
    that exact version is yanked. Only crates.io sources are checked - workspace
    members and git/path deps have no crates.io verdict to report.
  * go.mod is thinner on purpose: the `go` directive is checked against
    endoflife.date's Go cycles (real data), and every other `require` is listed
    as informational. Nothing publishes per-module Go end-of-life dates, so we
    do not invent any.

Dockerfile (`Dockerfile` next to the lockfile, or point `lockfile` at one):
  * `FROM <image>:<tag>` lines for well-known official images are matched
    against endoflife.date cycles. Anything we can't match is skipped silently.

The runtime cycle (node or python) is checked against the public
endoflife.date API, with attribution. The version checked comes from the most
exact declaration the repo has - .nvmrc, .node-version or .python-version first,
then package.json `engines`, then pyproject.toml `requires-python` - and the
finding names the file it came from. A range is checked at its lower bound and
says so; a spec that names no version we can place on a cycle ('lts/*', '>=3') is
reported as unknown rather than guessed at.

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
NPM_API = "https://registry.npmjs.org/{name}/{version}"
CRATES_API = "https://crates.io/api/v1/crates/{name}/{version}"
ATTRIBUTION = ("Runtime and base-image end-of-life dates provided by endoflife.date; "
               "package status from PyPI (pypi.org), the npm registry and crates.io")
UA = {"User-Agent": "eol-watch-action/1.4 (github.com/kimoribot/eol-watch-action)"}

# Cap registry lookups per run so a huge lockfile can't stall a CI job. When a
# lockfile has more pins than this, the summary says so instead of going quiet.
MAX_PYPI_LOOKUPS = 100
MAX_REGISTRY_LOOKUPS = 100

# endoflife.date lookups per run. Each product is asked once and cached, so this
# only bites on a run that checks a lot of products at once; when it does, the
# summary says so rather than going quiet.
MAX_RUNTIME_LOOKUPS = 10

# Files that pin an exact runtime version, per endoflife.date product, best first.
# `.nvmrc`/`.node-version`/`.python-version` hold one version each, so they beat a
# range in package.json `engines` or pyproject `requires-python`.
RUNTIME_PINFILES = {
    "node": (".nvmrc", ".node-version"),
    "python": (".python-version",),
}

# endoflife.date answers, product -> cycles, for the current run. One analyze()
# call is one run: each product is asked once, and the lookup cap is counted here.
_CYCLE_CACHE = {}
_CYCLE_LOOKUPS = [0]

# go.mod requires are listed without a verdict (nothing publishes per-module Go
# EOL dates), so they are capped far lower: they are a reading list, not findings.
MAX_GO_MODULE_ROWS = 50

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

# Lockfile kinds read as plain text rather than JSON or TOML.
TEXT_KINDS = ("yarn", "pnpm", "gomod", "cargo")


def load_lock(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def lockfile_kind(path):
    """What kind of lockfile is this, judged by filename (per the `lockfile` input)."""
    base = os.path.basename(path or "").lower()
    if base == "package-lock.json":
        return "npm"
    if base == "yarn.lock":
        return "yarn"
    if base == "pnpm-lock.yaml":
        return "pnpm"
    if base == "go.mod":
        return "gomod"
    if base == "cargo.lock":
        return "cargo"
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


def fetch_npm(name, version, timeout=15):
    """Public npm registry metadata for one exact version (deprecation is per-release).

    Same registry data npm itself shows on install, so yarn and pnpm locks get
    the same verdict a package-lock.json would - minus the lockfile's own copy.
    """
    url = NPM_API.format(name=urllib.parse.quote(name, safe=""),
                         version=urllib.parse.quote(version, safe=""))
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def fetch_crates(name, version, timeout=15):
    """Public crates.io API for one exact version (yank status is per-release)."""
    url = CRATES_API.format(name=urllib.parse.quote(name, safe=""),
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


# ---------------------------------------------------------------------------
# yarn.lock / pnpm-lock.yaml / go.mod / Cargo.lock
#
# All four are parsed line-wise with the stdlib: no YAML/TOML dependency is
# added, and each parser reads only the keys that carry a name and a version.


def _unquote(text):
    text = (text or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    return text


def _name_range_split(text):
    """Index of the '@' separating an npm name from its range/version, else -1.

    A plain name owns no other '@' (`left-pad@^1.3.0` splits at the first), and
    a scoped name owns its leading one (`@babel/core@7.0.0` splits at the first
    '@' after the '/').
    """
    if text.startswith("@"):
        slash = text.find("/")
        return text.find("@", slash) if slash != -1 else -1
    return text.find("@", 1)


_UNPINNED_PROTOCOLS = ("workspace:", "file:", "link:", "portal:", "git:", "git+",
                       "github:", "http://", "https://", "ssh://")


def _split_npm_descriptor(desc):
    """(name, range) from a yarn/npm dependency descriptor, best effort.

    Handles `left-pad@^1.3.0`, `@babel/core@7.0.0`, `@scope/x@npm:1.2.3` and
    aliases (`alias@npm:real@1.2.3` -> `real`, `1.2.3`). Workspace, file, link
    and git refs have no registry version, so they come back with an empty range
    rather than a made-up one.
    """
    desc = _unquote(desc)
    if not desc:
        return "", ""
    idx = _name_range_split(desc)
    name, rng = (desc[:idx], desc[idx + 1:]) if idx > 0 else (desc, "")
    rng = rng.strip()
    if rng.startswith("npm:"):
        target = rng[len("npm:"):]
        t = _name_range_split(target)
        if t > 0:                       # alias: `x@npm:real@1.2.3`
            return target[:t], target[t + 1:].strip()
        return name, target             # `x@npm:1.2.3` keeps the descriptor's name
    if rng.startswith(_UNPINNED_PROTOCOLS):
        return name, ""
    return name, rng


def parse_yarn_lock(text):
    """Pinned [{name, version}] from a yarn.lock, v1 classic or Berry.

    Returns (pins, flavour, note). Berry blocks carry an explicit `version:`
    ("1.2.3" is the resolved version); v1 blocks take the version out of the
    resolved tarball URL. Anything we can't read is dropped, not guessed.
    """
    flavour = yarn_lock_flavour(text)
    if flavour == "berry":
        return _parse_yarn_berry(text)
    return _parse_yarn_v1(text)


def yarn_lock_flavour(text):
    """'berry' when the lock carries Yarn 2+ `__metadata:`, else 'v1'."""
    for line in text.splitlines():
        if line.strip() == "__metadata:":
            return "berry"
    return "v1"


def _parse_yarn_v1(text):
    pins, seen, block = [], set(), []

    def flush():
        if not block:
            return
        names = set()
        for desc in re.split(r",\s+", block[0].rstrip(":")):
            name, _rng = _split_npm_descriptor(desc.strip())
            if name:
                names.add(name)
        version = ""
        resolved = ""
        for line in block[1:]:
            m = re.match(r'^\s*version\s+"?([^"\s]+)"?\s*$', line)
            if m:
                version = m.group(1)
            m = re.match(r'^\s*resolved\s+"?(\S+?)"?\s*$', line)
            if m:
                resolved = m.group(1)
        if resolved and not _registry_ref(resolved):
            version = ""  # git/file/link ref: not a registry package we can look up
        for name in sorted(names):
            if version and _looks_like_version(version) and (name, version) not in seen:
                seen.add((name, version))
                pins.append({"name": name, "version": version})
        block.clear()

    for raw in text.splitlines():
        line = raw.rstrip("\n")
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not line[0].isspace():           # a new descriptor block
            flush()
            block.append(stripped)
        elif block:
            block.append(line)
    flush()
    return pins, "v1", ""


# Registry hosts a yarn v1 `resolved:` can point at. Anything else (git+ssh://,
# file:, a corporate mirror we can't name) has no npm-registry record to check.
REGISTRY_HOSTS = ("registry.npmjs.org", "registry.yarnpkg.com", "registry.npmjs.com")


def _registry_ref(url):
    return any(host in (url or "") for host in REGISTRY_HOSTS)


def _parse_yarn_berry(text):
    pins, seen = [], set()
    name = version = ""
    in_metadata = False

    def flush():
        nonlocal name, version
        if name and version and _looks_like_version(version) and (name, version) not in seen:
            seen.add((name, version))
            pins.append({"name": name, "version": version})
        name = version = ""

    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not raw[0].isspace():            # descriptor line: `name@range:`
            flush()
            in_metadata = stripped == "__metadata:"
            if in_metadata:
                continue
            desc = stripped[:-1] if stripped.endswith(":") else stripped
            name, rng = _split_npm_descriptor(desc)
            if "@" not in _unquote(desc) or not rng:
                # Not a `name@range` descriptor, or the range is a workspace:/
                # link:/git: ref: a workspace member has no registry version, so
                # its `version:` line is not something we can look up.
                name = ""
        elif in_metadata:
            continue  # `__metadata:` holds the lockfile's own version, not a package
        else:
            m = re.match(r'^version:\s*"?([^"\s]+)"?\s*$', stripped)
            if m and name:
                version = m.group(1)
    flush()
    return pins, "berry", ""


def parse_pnpm_lock(text):
    """Pinned [{name, version}] from a pnpm-lock.yaml (v6+ `packages:`/`snapshots:`).

    Returns (pins, note). Only the `packages:` and `snapshots:` sections hold
    resolved versions - `importers:`/`specifiers:` hold ranges and are skipped.
    Keys look like `/accepts@1.3.8` (v6), `accepts@1.3.8` (v9) and, on the older
    v5 layout, `/left-pad/1.3.0`. Peer-dep suffixes and query strings collapse
    onto the base version; a key whose version part isn't a version (links,
    directory deps, aliases) is dropped rather than guessed at.
    """
    pins, seen, section = [], set(), ""
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if not raw[0].isspace():                      # top-level key
            section = raw.strip().rstrip(":")
            continue
        if section not in ("packages", "snapshots"):
            continue
        stripped = raw.strip()
        if not stripped.endswith(":"):
            continue
        name, version = _pnpm_key(_unquote(stripped[:-1]))
        if not name or not _looks_like_version(version):
            continue
        if (name, version) in seen:
            continue
        seen.add((name, version))
        pins.append({"name": name, "version": version})
    return pins, ""


def _looks_like_version(text):
    """Loose semver-ish test: 1.2.3, 1.2, 1.2.0-beta.1, 2024.2.2 - not 'latest'."""
    return bool(re.match(r"^\d+(\.[\w.-]+)*$", text or ""))


def _pnpm_key(key):
    """(name, version) from one pnpm `packages:`/`snapshots:` key, or ('', '').

    v6 writes `/accepts@1.3.8` and `/@babel/core@7.0.0`, v9 drops the leading
    slash, v5 separated with a slash (`/left-pad/1.3.0`). Rather than assume
    which, the split is the first `@` or `/` (after any scope) that is followed
    by a digit - that is where a version starts. Peer-dep suffixes (`(peer@1)`,
    `_peer@2`) and query strings are stripped so aliased copies collapse onto
    the one version they resolve to. Anything else (git refs, `link:` dirs) has
    no digit-led version and comes back empty instead of guessed.
    """
    body = (key or "").strip()
    if not body:
        return "", ""
    body = body[1:] if body.startswith("/") else body
    body = body.split("(", 1)[0].split("?", 1)[0]
    scoped = body.startswith("@")
    search_from = body.find("/") + 1 if scoped else 0
    split = -1
    for i, ch in enumerate(body):
        if i < search_from or ch not in "@/" or i + 1 >= len(body):
            continue
        if body[i + 1].isdigit():
            split = i
            break
    if split == -1:
        return "", ""
    name, version = body[:split], body[split + 1:].split("_", 1)[0]
    if scoped:
        if "/" not in name:
            return "", ""  # `@scope` with no package part: nothing to look up
    elif "@" in name or "/" in name or _looks_like_version(name):
        # An unscoped name with another `@` in it, or one that is itself a
        # version, is an alias key (`x@npm:real@1.0.0`, v6 `/1.2.3_real@1`). The
        # name it shows is not the package on the registry, so skip it rather
        # than report a verdict about the wrong package.
        return "", ""
    return name, version


def parse_go_mod(text):
    """Go directive + requires from a go.mod. Returns (go_version, requires).

    `requires` is [{module, version, indirect}] from single-line `require` lines
    and `require ( ... )` blocks. `// indirect` is read as a flag, not dropped,
    so the summary can tell a direct dependency from a transitive one.
    `exclude`/`replace` lines are not requirements and are ignored.
    """
    go_version, requires, seen = "", [], set()
    in_block = False
    for raw in text.splitlines():
        line = raw.split("//", 1)[0].strip()
        indirect = "// indirect" in raw
        if not line:
            continue
        if in_block:
            if line == ")":
                in_block = False
                continue
            m = re.match(r"^(\S+)\s+(\S+)", line)
            if not m:
                continue
            mod, version = m.group(1), m.group(2)
            if mod not in seen:
                seen.add(mod)
                requires.append({"module": mod, "version": version, "indirect": indirect})
            continue
        if line in ("require", "require ("):
            in_block = line.endswith("(")
            continue
        m = re.match(r"^require\s+(\S+)\s+(\S+)", line)
        if m:
            mod, version = m.group(1), m.group(2)
            if mod not in seen:
                seen.add(mod)
                requires.append({"module": mod, "version": version, "indirect": indirect})
            continue
        m = re.match(r"^go\s+(\S+)", line)
        if m and not go_version:
            go_version = m.group(1)
    return go_version, requires


def parse_cargo_lock(text):
    """Pinned [{name, version, source}] from a Cargo.lock. Returns (pins, note).

    Uses tomllib when available (Cargo.lock is TOML) and falls back to a
    line-wise reader of `[[package]]` blocks otherwise, so a runner on an older
    Python still gets crates.io verdicts.
    """
    data, _note = _load_toml(text, "Cargo.lock")
    if data is not None:
        out = []
        for pkg in data.get("package") or []:
            if not isinstance(pkg, dict):
                continue
            name = str(pkg.get("name") or "")
            version = str(pkg.get("version") or "")
            if name and version:
                out.append({"name": name, "version": version,
                            "source": str(pkg.get("source") or "")})
        return out, ""
    return _parse_cargo_lock_lines(text), ""


def _parse_cargo_lock_lines(text):
    out, cur = [], {}

    def flush():
        if cur.get("name") and cur.get("version"):
            out.append({"name": cur["name"], "version": cur["version"],
                        "source": cur.get("source", "")})
        cur.clear()

    for raw in text.splitlines():
        line = raw.strip()
        if line == "[[package]]":
            flush()
            continue
        m = re.match(r'^(name|version|source)\s*=\s*"([^"]*)"', line)
        if m:
            cur[m.group(1)] = m.group(2)
    flush()
    return out


def npm_deprecated(deps, today, max_lookups=MAX_REGISTRY_LOOKUPS, source="npm registry"):
    """npm registry verdicts for pinned {name, version} deps (yarn/pnpm locks).

    Deprecation is per-version on the registry, which is what a lockfile pins, so
    this is the same notice npm prints on install. Unknown stays unknown: a 404
    or an unreachable registry is a warning row, never a guess.
    """
    return _registry_findings(deps, fetch_npm, max_lookups, source, _npm_verdict)


def _npm_verdict(data):
    """(kind, detail) for a deprecated npm release, or None when it looks fine."""
    msg = str((data or {}).get("deprecated") or "").strip()
    if msg:
        return "deprecated package", msg[:120]
    return None


def cratesio_pins(pins):
    """Only Cargo.lock entries that came from a registry.

    Workspace members carry no `source` at all and git/path deps carry a
    non-crates.io one; neither has a crates.io record to look up, so claiming a
    verdict for them would be a guess. They are left out, and the summary says
    how many were.
    """
    return [p for p in pins if "registry+https://github.com/rust-lang/crates.io-index"
            in (p.get("source") or "")]


def crates_yanked(deps, today, max_lookups=MAX_REGISTRY_LOOKUPS):
    """crates.io verdicts for pinned Cargo.lock deps. Yanked = error-level."""
    return _registry_findings(deps, fetch_crates, max_lookups, "crates.io", _crate_verdict)


def _crate_verdict(data):
    yanked = bool((data or {}).get("yanked"))
    if yanked:
        reason = str((data or {}).get("yanked_reason") or "").strip()
        return "yanked package", ("version yanked on crates.io: " + reason)[:120] if reason \
            else "version yanked on crates.io"
    return None


def _registry_findings(deps, fetch, max_lookups, source, verdict):
    """Shared per-package registry loop: dedupe, cap, and honest unknowns.

    Pins are deduped before any HTTP (a lockfile repeats one version across many
    dependents), so each (name, version) costs at most one request. One package
    failing (404, 5xx) is a warning row and the run carries on; the registry
    being unreachable stops the loop with a single note - same shape as the PyPI
    path, so the summary reads alike whichever lockfile you point at.
    """
    findings = []
    unique = {}
    for dep in deps:
        unique[(dep["name"].lower(), dep["version"])] = dep
    ordered = [unique[key] for key in sorted(unique)]
    if len(ordered) > max_lookups:
        findings.append({"kind": "note", "item": f"{source} lookup limit", "state": "unknown",
                         "detail": f"{len(ordered)} pins in the lockfile, only the first "
                                   f"{max_lookups} were looked up on {source}"})
    checked = requests = 0
    for dep in ordered[:max_lookups]:
        name, version = dep["name"], dep["version"]  # the lockfile's own spelling, not the dedupe key
        requests += 1
        try:
            data = fetch(name, version)
        except urllib.error.HTTPError as exc:
            why = (f"no such version on {source}" if exc.code == 404
                   else f"{source} returned HTTP {exc.code} - no verdict")
            findings.append({"kind": "unknown package", "item": f"{name}@{version}",
                             "state": "unknown", "detail": why,
                             "version": version, "eol": None, "source": source})
            continue
        except (urllib.error.URLError, TimeoutError, OSError):
            findings.append({"kind": "note", "item": source, "state": "unknown",
                             "detail": f"{source} unreachable right now - no package verdicts"})
            return findings
        checked += 1
        found = verdict(data)
        if found:
            kind, detail = found
            findings.append({"kind": kind, "item": f"{name}@{version}", "state": "past",
                             "detail": detail, "version": version, "eol": None, "source": source})
    if checked and not any(f["state"] == "past" for f in findings):
        findings.append({"kind": "note", "item": f"{checked} packages checked", "state": "ok",
                         "detail": f"no deprecated or yanked releases on {source}"})
    return findings


def check_go_mod(go_version, requires, today, warn_days, max_rows=MAX_GO_MODULE_ROWS):
    """go.mod findings: the `go` directive gets a real verdict, modules don't.

    endoflife.date tracks the Go toolchain, not individual modules, so requires
    are listed as informational rows (state "info", never failing) and the
    README says exactly that. Claiming a per-module EOL we don't have would be
    worse than saying nothing.
    """
    findings = []
    if go_version:
        major = ".".join(re.findall(r"\d+", go_version)[:2]) or major_of(go_version)
        try:
            cycles = fetch_cycles("go")
        except (urllib.error.URLError, TimeoutError, OSError):
            findings.append({"kind": "note", "item": f"go {go_version}", "state": "unknown",
                             "detail": "endoflife.date unreachable right now - no Go verdict"})
            cycles = None
        if cycles is not None:
            if not isinstance(cycles, list):
                cycles = []
            cycle = cycle_for(cycles, major)
            if cycle is None:
                findings.append({"kind": "note", "item": f"go {go_version}", "state": "unknown",
                                 "detail": f"no endoflife.date cycle matches '{major or go_version}'"})
            else:
                state, d = eol_status(cycle, today)
                detail = _eol_detail(state, d, today, warn_days)
                if detail is None and state == "unknown":
                    detail = "no published end-of-life date yet"
                if detail is not None:
                    findings.append({"kind": f"go {major}", "item": f"go.mod: go {go_version}",
                                     "state": state, "version": go_version, "eol": d,
                                     "detail": detail, "source": "endoflife.date"})
    listed = [r for r in requires if not r.get("indirect")] or requires
    for req in listed[:max_rows]:
        findings.append({"kind": "go module", "item": f"{req['module']}@{req['version']}",
                         "state": "info", "version": req["version"], "eol": None,
                         "detail": "listed for reference: no public per-module Go end-of-life data",
                         "source": "go.mod"})
    if len(listed) > max_rows:
        findings.append({"kind": "note", "item": "go.mod requires", "state": "unknown",
                         "detail": f"{len(listed)} requires, only the first {max_rows} are listed"})
    return findings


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
            python_unpinned=0, docker_bases=None, lockfile="", npm_pins=None,
            cargo_pins=None, gomod=None, root=None, runtime_products=None):
    """All findings for one run.

    `root` is the folder the repo's own files (package.json, pyproject.toml,
    .nvmrc, .python-version) are read from; it defaults to the lockfile's folder.
    `runtime_products` overrides which runtimes are checked - by default the ones
    the repo declares itself, so a Node repo gets no Python verdict either way.
    """
    reset_cycle_cache()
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
    if npm_pins:
        # yarn.lock and pnpm-lock.yaml resolve npm packages, so the verdict comes
        # from the same registry a package-lock.json would have been checked against.
        findings.extend(npm_deprecated(npm_pins, today))
    if cargo_pins:
        registry = cratesio_pins(cargo_pins)
        skipped = len(cargo_pins) - len(registry)
        if skipped:
            findings.append({"kind": "note", "item": f"{skipped} non-crates.io packages",
                             "state": "unknown",
                             "detail": "workspace members and git/path deps have no crates.io "
                                       "record, so they are not checked"})
        if registry:
            findings.extend(crates_yanked(registry, today))
    if gomod:
        findings.extend(check_go_mod(gomod[0], gomod[1], today, warn_days))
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
    root = root or (os.path.dirname(lockfile) or ".")
    if runtime_products is None:
        runtime_products = [runtime] if runtime else declared_products(lock, root)
    for product in runtime_products:
        specs, notes = runtime_specs(product, lock, engines_spec if runtime else "", root)
        if not specs and not notes:
            findings.append({"kind": "note", "item": product, "state": "unknown",
                             "detail": f"nothing in this repo declares a {product} version "
                                       "(no .nvmrc/.node-version/.python-version, package.json "
                                       "engines or pyproject.toml requires-python) - no verdict"})
            continue
        findings.extend(check_runtime(product, specs, today, warn_days, notes))
    return findings


def declared_products(lock, root):
    """Which runtimes this repo declares, in check order.

    Only products with something to read are checked: a Node repo gets no
    'unknown' row about Python, and vice versa. That is the same rule the
    base-image check follows - no basis for a verdict means no row at all.
    """
    return [p for p in ("node", "python") if runtime_specs(p, lock, "", root)[0]]


# ---------------------------------------------------------------------------
# Runtime version pins (Node.js and Python) - v1.4
#
# A repo can declare its runtime in more than one place and they do not always
# agree, so every place we understand is read, the most exact one wins, and the
# finding says which file the verdict came from. A spec we cannot name honestly
# (`lts/*`, a bare upper bound) is reported as unknown instead of guessed at, and
# a range is checked at its lower bound with a caveat that says exactly that.


# LTS codenames we can name from offline knowledge. An unknown codename is
# reported as unknown rather than mapped to a guess.
NODE_LTS_CODENAMES = {
    "hydrogen": "18",
    "iron": "20",
    "jod": "22",
}


def reset_cycle_cache():
    """Forget this run's endoflife.date lookups. main() and the tests call this."""
    _CYCLE_CACHE.clear()
    _CYCLE_LOOKUPS[0] = 0


def cycles_for(product):
    """(cycles, note) from endoflife.date, asked at most once per product per run.

    Never raises: a failed lookup comes back as (None, note) so the caller can say
    "could not check" instead of breaking the build. `note` explains a None -
    'unreachable' for a network failure, 'no data' for a bad response, or a
    sentence when MAX_RUNTIME_LOOKUPS was already spent.
    """
    if product in _CYCLE_CACHE:
        return _CYCLE_CACHE[product], ""
    if _CYCLE_LOOKUPS[0] >= MAX_RUNTIME_LOOKUPS:
        return None, (f"only {MAX_RUNTIME_LOOKUPS} endoflife.date lookups are made per run, "
                      f"and they are spent - '{product}' was not checked")
    _CYCLE_LOOKUPS[0] += 1
    try:
        cycles = fetch_cycles(product)
    except (urllib.error.URLError, TimeoutError, OSError):
        return None, "unreachable"
    if not isinstance(cycles, list):
        return None, "no data"
    _CYCLE_CACHE[product] = cycles
    return cycles, ""


def _split_unions(spec):
    """['>=14 <16', '>=18'] - a spec is a union of AND-clauses."""
    return [p.strip() for p in re.split(r"\|\|", (spec or "").strip()) if p.strip()]


def _bounds_are_one_cycle(floor, ceiling):
    """True when a range cannot leave the cycle it starts in."""
    return floor is not None and ceiling is not None and ceiling == floor


# One comparator-and-version, and a whole AND-clause made of them. Anything that
# does not match these is unreadable, and unreadable is reported as unknown.
_NODE_ONE = r"(?:(?:>=|<=|>|<|\^|~|=)\s*)?v?\d+(?:\.[0-9xX*]+)*"
_NODE_CLAUSE = re.compile(
    rf"(?:{_NODE_ONE}[ ,]*)+|(?:v?\d+(?:\.\d+)*)[ ,]+-[ ,]+v?\d+(?:\.\d+)*")
_NODE_COMP = re.compile(r"(>=|<=|>|<|\^|~|=)?\s*(v?\d+(?:\.[0-9xX*]+)*)")
_PY_ONE = r"(?:(?:===|==|~=|!=|<=|>=|<|>|\^)\s*)?v?\d+(?:\.\d+|\.\*)*(?:\.?(?:a|b|rc|dev|post)\d+)*"
_PY_CLAUSE = re.compile(rf"(?:{_PY_ONE}[ ,]*)+")
_PY_COMP = re.compile(r"(===|==|~=|!=|<=|>=|<|>|\^)?\s*(v?\d+(?:\.\d+|\.\*)*"
                      r"(?:\.?(?:a|b|rc|dev|post)\d+)*)")


def node_cycle_of(spec):
    """(cycle, caveat) naming the endoflife.date Node cycle a spec pins to.

    cycle is '' when the spec cannot be named honestly: 'lts/*' follows whichever
    release is LTS right now, and an upper bound alone ('<20') could be any older
    release. A range that spans several majors is checked at its lower bound and
    the caveat says so - that is the honest limit of reading a range offline.
    """
    s = re.sub(r"\s+", " ", (spec or "").strip().lower()).strip(" =")
    if not s:
        return "", "nothing is pinned"
    if s in ("*", "x", "any", "latest", "current", "node", "*.*.*"):
        return "", f"'{spec}' names no particular version"
    m = re.fullmatch(r"lts[/:]?([\w*]*)", s)
    if m:
        codename = m.group(1)
        if not codename or codename == "*":
            return "", f"'{spec}' follows whichever release is LTS right now, which offline we cannot know"
        cycle = NODE_LTS_CODENAMES.get(codename)
        if cycle:
            return cycle, f"'{spec}' is Node {cycle}"
        return "", f"LTS codename '{codename}' is not one we know, so there is no cycle to look up"

    floors, ceilings = [], []
    for part in _split_unions(s):
        bounds = _node_clause(part)
        if bounds is None:
            return "", f"'{spec}' is not a Node version range we can read"
        floor, ceiling = bounds
        if floor is not None:
            floors.append(floor)
        if ceiling is not None:
            ceilings.append(ceiling)
    if not floors:
        return "", f"'{spec}' has no lower bound, so it could be any older release"
    low = min(floors)  # a union can run as low as its lowest alternative
    high = max(ceilings) if ceilings else None
    if _bounds_are_one_cycle(low, high):
        return str(low), ""
    return str(low), f"'{spec}' is checked at its lower bound, {low}.x"


def _node_clause(part):
    """(floor, ceiling) majors for one AND-clause, or None if unreadable."""
    if not _NODE_CLAUSE.fullmatch(part):
        return None
    hyphen = re.fullmatch(r"(v?\d+(?:\.\d+)*)\s+-\s+(v?\d+(?:\.\d+)*)", part)
    if hyphen:  # npm's "16 - 18" means >=16 <=18
        return _node_major(hyphen.group(1)), _node_major(hyphen.group(2))
    floor, ceiling = None, None
    for op, ver in _NODE_COMP.findall(part):
        major = _node_major(ver)
        if major is None:
            return None
        if op in ("<", "<="):
            limit = major - 1 if op == "<" else major
            ceiling = limit if ceiling is None else min(ceiling, limit)
        elif op == ">":
            floor = major + 1 if floor is None else max(floor, major + 1)
        elif op in ("^", "~"):
            # ^22.0.0 is >=22 <23 and ~22.1.0 is >=22.1 <22.2: both stay in 22.x
            floor = major if floor is None else max(floor, major)
            ceiling = major if ceiling is None else min(ceiling, major)
        else:  # bare, "=", or ">="
            floor = major if floor is None else max(floor, major)
            if op in ("", "="):
                ceiling = major if ceiling is None else min(ceiling, major)
    return floor, ceiling


def _node_major(ver):
    """The major of a Node version token, or None when it is not a plain number."""
    m = re.fullmatch(r"v?(\d+)(?:\.[0-9xX*]+)*", ver)
    return int(m.group(1)) if m else None


def python_cycle_of(spec):
    """(cycle, caveat) naming the endoflife.date Python cycle a PEP 440 spec pins to.

    endoflife.date's Python cycles are major.minor ('3.12'), so that is what we
    name, and a spec that names no minor release ('>=3') is unknown rather than
    rounded up. A range spanning several minors is checked at its lower bound,
    caveat included.
    """
    s = (spec or "").split("#")[0].strip()
    if not s:
        return "", "nothing is pinned"
    floors, ceilings = [], []
    for part in _split_unions(s):
        bounds = _python_clause(part)
        if isinstance(bounds, str):
            return "", f"'{spec}': {bounds}"
        if bounds is None:
            return "", f"'{spec}' is not a Python version specifier we can read"
        floor, ceiling = bounds
        if floor is not None:
            floors.append(floor)
        if ceiling is not None:
            ceilings.append(ceiling)
    if not floors:
        return "", f"'{spec}' has no lower bound, so it could be any older release"
    low = min(floors)
    high = max(ceilings) if ceilings else None
    cycle = f"{low[0]}.{low[1]}"
    if _bounds_are_one_cycle(low, high):
        return cycle, ""
    return cycle, f"'{spec}' is checked at its lower bound, {cycle}"


def _python_clause(part):
    """(floor, ceiling) (major, minor) bounds for one AND-clause.

    None when the clause is unreadable, a str when it is readable but names no
    cycle we can name (that string is the honest reason to show the user).
    """
    if not _PY_CLAUSE.fullmatch(part):
        return None
    floor, ceiling = None, None
    for op, ver in _PY_COMP.findall(part):
        if op == "!=":
            return "an exclusion ('!=') does not say which version runs"
        if op == "===":
            return "'===' is not a version we can place on a cycle"
        key = _python_key(ver)
        if key is None:
            return "it names no exact major.minor for endoflife.date's Python cycles"
        if op in ("<", "<="):
            limit = (key[0], key[1] - 1) if op == "<" else key
            ceiling = limit if ceiling is None else min(ceiling, limit)
        elif op == ">":
            limit = (key[0], key[1] + 1)
            floor = limit if floor is None else max(floor, limit)
        elif op == "^":
            # ^3.9 is >=3.9,<4.0: it can run on any later 3.x, so only the floor
            # is known and the verdict has to be labelled a lower bound.
            floor = key if floor is None else max(floor, key)
        elif op == "~=":
            # ~=3.9 is >=3.9,<3.10: one minor release, so both bounds are known
            floor = key if floor is None else max(floor, key)
            ceiling = key if ceiling is None else min(ceiling, key)
        else:  # bare, "==", or ">="
            floor = key if floor is None else max(floor, key)
            if op in ("", "=="):
                ceiling = key if ceiling is None else min(ceiling, key)
    return floor, ceiling


def _python_key(ver):
    """(major, minor) of a PEP 440 release, or None when it names no minor."""
    m = re.fullmatch(r"v?(\d+)\.(\d+)(?:\.\d+)?(?:\.?(?:a|b|rc|dev|post)\d+)*", ver)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def cycle_of(product, spec):
    """(cycle, caveat) for a spec, dispatched on the endoflife.date product."""
    if product == "node":
        return node_cycle_of(spec)
    if product == "python":
        return python_cycle_of(spec)
    return "", f"eol-watch does not know how to read a {product} version specifier"


def read_version_file(path):
    """(version, note) pinned by a `.nvmrc`/`.node-version`/`.python-version` file.

    One version per line, comments allowed. A `.python-version` can list several
    (pyenv writes them newest-first) and nvmrc files can too; the first line is
    what the version manager selects, and the note says how many there are rather
    than pretending the others do not exist. A missing file is not an error: it
    just pins nothing.
    """
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return "", ""
    versions = [line.split("#")[0].strip() for line in text.splitlines()]
    versions = [v for v in versions if v]
    if not versions:
        return "", ""
    note = ""
    if len(versions) > 1:
        note = (f"{os.path.basename(path)} lists {len(versions)} versions "
                f"({', '.join(versions[:3])}); the first line is what the version manager selects")
    return versions[0], note


def runtime_pinfiles(product, root):
    """[(spec, where)] and [note] for the exact-pin files of one product, best first."""
    out, notes = [], []
    for name in RUNTIME_PINFILES.get(product, ()):
        path = os.path.join(root or ".", name)
        if not os.path.isfile(path):
            continue
        version, note = read_version_file(path)
        if version:
            out.append((version, name))
        if note:
            notes.append(note)
    return out, notes


def pyproject_requires_python(path):
    """The `requires-python` a pyproject.toml declares, or '' (PEP 621)."""
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return ""
    data, _note = _load_toml(text, "pyproject.toml")
    if not isinstance(data, dict):
        return ""
    project = data.get("project")
    if isinstance(project, dict):
        spec = project.get("requires-python")
        if spec:
            return str(spec)
    return ""


def package_json_engines(path):
    """(node_spec, python_spec) from a package.json `engines` field. '' if absent.

    package-lock.json mirrors this in its root package entry, which is how the npm
    path already read it; reading the manifest directly means the check works
    whatever lockfile was pointed at.
    """
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return "", ""
    engines = data.get("engines") if isinstance(data, dict) else None
    if not isinstance(engines, dict):
        return "", ""
    return str(engines.get("node") or ""), str(engines.get("python") or "")


def runtime_specs(product, lock, engines_spec, root):
    """([spec, where] declarations, [note]) for one product's version, best first.

    Exact pin files (.nvmrc, .node-version, .python-version) come first because
    they name one version; a range in package.json `engines` or pyproject
    `requires-python` is weaker evidence and is listed after it.
    """
    root = root or "."
    specs, notes = runtime_pinfiles(product, root)
    if engines_spec:
        specs.append((engines_spec, f"{product} version given as an input"))
    node_engine, python_engine = package_json_engines(os.path.join(root, "package.json"))
    lock_product, lock_spec = runtime_from_engines(lock)
    if product == "node":
        declared = node_engine or (lock_spec if lock_product == "node" else "")
        if declared:
            specs.append((declared, "package.json engines.node"))
    elif product == "python":
        declared = pyproject_requires_python(os.path.join(root, "pyproject.toml"))
        where = "pyproject.toml requires-python"
        if not declared:
            declared = python_engine or (lock_spec if lock_product == "python" else "")
            where = "package.json engines.python"
        if declared:
            specs.append((declared, where))
    return specs, notes


def check_runtime(product, specs, today, warn_days, notes=()):
    """endoflife.date verdict for one runtime, from its most exact declaration.

    One verdict is issued per product - from the best pin we can name - and any
    other declaration pointing at a different cycle is listed alongside it rather
    than dropped, so a repo whose .nvmrc and engines field disagree shows both.
    """
    findings = [{"kind": "note", "item": f"{product} version file", "state": "unknown",
                 "detail": note} for note in notes]
    named = []
    for spec, where in specs:
        cycle_id, caveat = cycle_of(product, spec)
        if not cycle_id:
            findings.append({"kind": "note", "item": f"{product} ({where})", "state": "unknown",
                             "detail": f"'{spec}': {caveat}"})
        else:
            named.append((cycle_id, spec, where, caveat))
    if not named:
        return findings

    cycles, note = cycles_for(product)
    if cycles is None:
        if note == "unreachable":
            detail = f"could not check (network): endoflife.date unreachable right now - no {product} verdict"
        elif note:
            detail = f"could not check {product}: {note}"
        else:
            detail = f"no endoflife.date data for {product}"
        findings.append({"kind": "note", "item": f"{product} {cycle_label(named[0][0])}",
                         "state": "unknown", "detail": detail})
        return findings

    cycle_id, spec, where, caveat = named[0]
    cycle = cycle_for(cycles, cycle_id)
    if cycle is None:
        findings.append({"kind": "note", "item": f"{product} ({where})", "state": "unknown",
                         "detail": f"no endoflife.date cycle matches '{cycle_id}'"})
        return findings
    state, d = eol_status(cycle, today)
    detail = _eol_detail(state, d, today, warn_days)
    if detail is None and state == "unknown":
        detail = "no published end-of-life date yet"
    if detail is not None:
        if caveat:
            detail = f"{detail} - {caveat}"
        findings.append({"kind": f"{product} {cycle_label(cycle_id)}", "item": f"{where}: {spec}",
                         "state": state, "version": cycle_id, "eol": d,
                         "detail": detail, "source": "endoflife.date"})
    for other_id, other_spec, other_where, _caveat in named[1:]:
        if other_id == cycle_id:
            continue
        findings.append({"kind": "note", "item": f"{product} ({other_where})", "state": "info",
                         "detail": f"'{other_spec}' also declares {product} {cycle_label(other_id)}; "
                                   f"the verdict above is from the more exact pin"})
    return findings


def cycle_label(cycle_id):
    """How a cycle reads in the summary: 'node 16.x', 'python 3.12'.

    A major-only cycle gets the '.x' so it reads as a range the way Node versions
    are written; endoflife.date's Python cycles are already major.minor.
    """
    return f"{cycle_id}.x" if "." not in cycle_id else cycle_id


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
            mark = {"past": "❌", "soon": "⚠️", "unknown": "ℹ️", "ok": "✅",
                    "info": "·"}[f["state"]]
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
    npm_pins, cargo_pins, gomod = None, None, None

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
        elif kind in TEXT_KINDS:
            try:
                with open(lockfile, encoding="utf-8") as f:
                    text = f.read()
            except OSError as exc:
                print(f"::error::cannot read {lockfile}: {exc}")
                return 2
            if kind == "yarn":
                npm_pins, _flavour, note = parse_yarn_lock(text)
            elif kind == "pnpm":
                npm_pins, note = parse_pnpm_lock(text)
            elif kind == "cargo":
                cargo_pins, note = parse_cargo_lock(text)
            else:
                gomod = parse_go_mod(text)
                note = ""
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
                        lockfile=lockfile, npm_pins=npm_pins, cargo_pins=cargo_pins,
                        gomod=gomod)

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
