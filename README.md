# eol-watch

Flag end-of-life runtimes, Docker base images and deprecated packages right in
your CI summary. One line in a workflow, zero setup, zero accounts.

```yaml
- uses: kimoribot/eol-watch-action@v1
```

## What it checks

- **Deprecated npm packages** — straight from the `deprecated` fields your own
  `package-lock.json` already carries (the same notices npm shows on install).
  No extra network calls, no dependency graph crawl.
- **Deprecated / yanked Python packages** — point `lockfile` at `poetry.lock`,
  `uv.lock`, or `pyproject.toml`. Each pinned dependency is looked up on the
  public [PyPI JSON API](https://pypi.org) and flagged when that exact release
  is **yanked** or the project carries a **deprecation classifier**. A 404 or
  no network is reported as *unknown*, never guessed.
- **Yarn and pnpm locks** — point `lockfile` at `yarn.lock` (v1 classic or
  Berry) or `pnpm-lock.yaml` (v6+). The pins resolve to ordinary npm packages,
  so each one gets the same deprecation verdict npm itself shows on install,
  looked up on the public npm registry. Git, workspace, and link refs have no
  registry version and are skipped, not guessed at.
- **Cargo.lock** — each crates.io-pinned version is flagged when that exact
  release is **yanked** on [crates.io](https://crates.io). Workspace members
  and git/path deps have no crates.io record and are left out (the summary
  says how many).
- **go.mod** — the `go` directive gets a real verdict against
  endoflife.date's Go cycles. Nothing publishes per-module Go end-of-life
  dates, so `require` lines are listed as a reading list, never as findings.
- **Docker base images** — `FROM node:20` and friends. A `Dockerfile` next to
  your lockfile is checked automatically (or point `lockfile` at any
  Dockerfile). Well-known official images (node, python, ruby, php, golang,
  debian, ubuntu, alpine) are matched against
  [endoflife.date](https://endoflife.date) cycles, including Debian/Ubuntu
  codenames (`debian:bookworm-slim`). Anything we can't match — private
  registries, `FROM ${BASE}`, digest pins, odd tags — is skipped silently
  rather than guessed at.
- **Runtime end-of-life (Node.js and Python)** — the runtime version your repo
  actually pins, checked against
  [endoflife.date](https://endoflife.date), with attribution. Read from, in order
  of exactness: `.nvmrc`, `.node-version`, `.python-version`, then
  `package.json` `engines.node` / `engines.python`, then `pyproject.toml`
  `requires-python`. The most exact declaration gives the verdict and the row
  names the file it came from; a second declaration pointing at a different
  cycle is listed alongside it rather than dropped. Each product is looked up
  once per run (capped at 10 lookups, and the summary says when the cap was hit),
  and no network means "could not check (network)" — never a guess, never a fail.

Results land in the workflow's step summary: a findings table plus a
dependency table with version, status, EOL date and days left, each row citing
its source (endoflife.date, pypi.org, the npm registry, or crates.io).

| Result | Item | Detail |
| --- | --- | --- |
| ❌ past | deprecated package `left-pad@1.3.0` | use String.prototype.padStart() |
| ❌ past | yanked package `badpkg==1.0.0` | release yanked: security hole |
| ❌ past | node base image `node:20-alpine3.19` | end of life 2026-04-30 (240 days ago) |
| ❌ past | node 16.x `package.json engines.node: >=16` | end of life 2023-09-11 (1200+ days ago) |
| ❌ past | python 3.8 `.python-version: 3.8` | end of life 2024-10-07 (790 days ago) |

It **never fails your build by default** (`fail-on: never`). Outbound calls are
one GET per endoflife.date product — the runtime check asks once per product per
run and caches the answer, capped at 10 lookups with the summary saying when the
cap was hit — plus one GET per Python dependency to pypi.org, per npm-registry
pin (package-lock pins need no calls — the lock carries them) and per crates.io
pin (each capped at 100 lookups, and the summary says when a cap was hit).
Nothing about your repo leaves it — only product names and versions are queried.

### What it can't know

- npm lockfile v1 carries no deprecation info — you get an honest note, not a
  guess (run `npm install` on npm 7+ to upgrade the lock).
- Version *ranges* in `pyproject.toml` (`^2.0`, `>=13`) are not resolved
  versions; they're counted as unpinned, not checked. Point `lockfile` at
  `poetry.lock` or `uv.lock` for the real pins.
- A runtime **range** is checked at its **lower bound only**. `engines.node:
  ">=18"` is checked as Node 18, and the row says so, because the range also
  allows 20 and 22. A range that cannot leave one cycle (`>=18 <19`, `^22.0.0`,
  `==3.12.1`) gets a plain verdict with no caveat.
- `lts/*` is unknown: it follows whichever release is LTS right now, and the
  action makes no network call to find out which that is. A named codename is
  resolved from a built-in table (`lts/hydrogen` → 18, `lts/iron` → 20,
  `lts/jod` → 22); a codename not in that table is unknown, not guessed.
- A Python spec that names no minor release (`>=3`, `3.*`) is unknown, because
  endoflife.date's Python cycles are major.minor. `!=` exclusions and `===` are
  unknown for the same reason: they don't say which version runs.
- PyPI has no per-package EOL date — deprecation/yank status is what it
  publishes, so that's what this reports.
- Nothing publishes per-module Go end-of-life dates, so `go.mod` requires are
  listed for reference only; the `go` directive gets the real verdict.
- Unofficial images, build-arg-driven bases and digest pins are skipped: no
  verdict beats a wrong verdict.
- `setup-python`'s `runtime-version` in a workflow file is not read: workflow YAML
  is out of scope, so a repo that pins Python only there gets no Python verdict.

## Usage

```yaml
name: hygiene
on:
  schedule:
    - cron: "0 6 * * 1"   # Monday morning
  pull_request:

jobs:
  eol-watch:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: kimoribot/eol-watch-action@v1
        with:
          lockfile: package-lock.json   # default; or yarn.lock / pnpm-lock.yaml /
                                        # go.mod / Cargo.lock / poetry.lock / uv.lock /
                                        # pyproject.toml / Dockerfile (auto-detected
                                        # by filename; a Dockerfile beside the
                                        # lockfile is checked too)
          runtime: ""                   # auto: every runtime the repo declares; or node / python
          warn-within-days: "90"        # ⚠️ when EOL is this close
          fail-on: never                # never | warning | error
```

### Inputs

| Input | Default | Meaning |
| --- | --- | --- |
| `lockfile` | `package-lock.json` | Path to `package-lock.json` (v2/v3), `yarn.lock`, `pnpm-lock.yaml`, `go.mod`, `Cargo.lock`, `poetry.lock`, `uv.lock`, `pyproject.toml`, or a `Dockerfile` — detected by filename |
| `runtime` | auto | `node` or `python`; empty = every runtime the repo declares (`.nvmrc`, `.node-version`, `.python-version`, `package.json` `engines`, `pyproject.toml` `requires-python`) |
| `warn-within-days` | `90` | Warn when a runtime or base image reaches end-of-life within N days |
| `fail-on` | `never` | `never`, `warning` (also fail on soon-EOL), or `error` (fail on past-EOL/deprecated/yanked). Never fails on something it could not check |

### Outputs

`failing` and `warnings` — counts you can gate other steps on.

## Trying it without adding it to a repo

The checker is a single dependency-free Python file (TOML lockfiles need
Python 3.11+ for `tomllib`; everything else runs on older 3.x too):

```bash
python3 check.py   # with EOLW_LOCKFILE pointing at any supported lockfile
```

`sample/` has working demos: `package-lock.json` (one deprecated package + a
node 16 engines field), `poetry.lock`, `pyproject.toml`, `uv.lock`, and a
multi-stage `Dockerfile`.

## Tests

```bash
python3 tools/run_tests.py   # no pytest needed, no network needed
```

## The paid part

This action is and stays free: one repo, one run, a summary table. If you
manage many repos and want **cross-repo end-of-life tracking — a dashboard
that watches every repo's runtimes, base images and packages, alerts before
EOL, and tracks who fixed it — that's the eol-watch org dashboard ($9/mo per
org)**. Not shipped yet; if you'd pay for it, open an issue here and say so —
that's the signal we build to.

## Data & attribution

Runtime and base-image end-of-life dates are provided by
[endoflife.date](https://endoflife.date); package status comes from
[PyPI](https://pypi.org), the [npm registry](https://registry.npmjs.org), and
[crates.io](https://crates.io). All are public APIs and every finding cites its
source. No personal data is collected or sent anywhere: the action reads only
your own lockfiles and Dockerfiles, and asks the public APIs about package
names and versions — nothing else.
