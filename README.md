# eol-watch

Flag end-of-life runtimes and deprecated npm packages right in your CI summary.
One line in a workflow, zero setup, zero accounts.

```yaml
- uses: kimoribot/eol-watch-action@v1
```

## What it checks

- **Deprecated packages** — straight from the `deprecated` fields your own
  `package-lock.json` already carries (the same notices npm shows on install).
  No extra network calls, no dependency graph crawl.
- **Runtime end-of-life** — reads your `package.json` `engines` field (node or
  python) and checks the major version against the public
  [endoflife.date](https://endoflife.date) API, with attribution.

Results land in the workflow's step summary as a table:

| Result | Item | Detail |
| --- | --- | --- |
| ❌ past | deprecated package `left-pad@1.3.0` | use String.prototype.padStart() |
| ❌ past | node 16.x `engines: >=16` | end of life 2023-09-11 (1200+ days ago) |

It **never fails your build by default** (`fail-on: never`). Nothing leaves
your repo except one GET to endoflife.date for the runtime cycle.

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
          lockfile: package-lock.json   # default
          runtime: ""                   # auto from package.json engines; or node / python
          warn-within-days: "90"        # ⚠️ when EOL is this close
          fail-on: never                # never | warning | error
```

### Inputs

| Input | Default | Meaning |
| --- | --- | --- |
| `lockfile` | `package-lock.json` | Path to your npm lockfile (v2 or v3; v1 gets an honest note, no guessing) |
| `runtime` | auto | `node` or `python`; empty = detect from `package.json` `engines` |
| `warn-within-days` | `90` | Warn when the runtime reaches end-of-life within N days |
| `fail-on` | `never` | `never`, `warning` (also fail on soon-EOL), or `error` (fail on past-EOL/deprecated) |

### Outputs

`failing` and `warnings` — counts you can gate other steps on.

## Trying it without adding it to a repo

The checker is a single dependency-free Python file:

```bash
python3 check.py   # with EOLW_LOCKFILE pointing at any package-lock.json
```

`sample/package-lock.json` is a working demo (one deprecated package + a
node 16 engines field).

## Tests

```bash
python3 tools/run_tests.py   # no pytest needed
```

## The paid part

This action is and stays free: one repo, one run, a summary table. If you
manage many repos and want **cross-repo end-of-life tracking — a dashboard
that watches every repo's runtimes and packages, alerts before EOL, and
tracks who fixed it — that's the eol-watch org dashboard ($9/mo per org)**.
Not shipped yet; if you'd pay for it, open an issue here and say so — that's
the signal we build to.

## Data & attribution

Runtime end-of-life dates are provided by
[endoflife.date](https://endoflife.date). No personal data is collected or
sent anywhere; the action makes exactly one outbound API call (the runtime
cycle list) and reads only your own lockfile.
