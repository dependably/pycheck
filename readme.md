# pycheck

Find and remove unused imports in Python files, and validate your committed packaging
config (`pyproject.toml`, `pip.conf`, `requirements*.txt`). Pure standard library — no
runtime dependencies — with AST-based analysis, safe backups, and machine-readable output
for CI.

[![Python versions](https://img.shields.io/badge/python-3.9%2B-blue.svg)](https://www.python.org/)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)

## Install

Requires Python 3.9 or later.

```bash
pip install Dependably.pycheck
```

This installs the `import-checker` command (also available as `python-import-checker`).

## Usage

```bash
import-checker [--check | --cleanup | --validate | --imports] <target> [options]
```

- `--check` — read-only analysis of unused imports (no changes)
- `--cleanup` — remove unused imports, writing a `.backup` beside each modified file
- `--validate` — validate committed packaging config under `<target>`
- `--imports` — export import facts as JSON for another tool (read-only, never a gate)

`<target>` is a `.py`/`.pyw` file or a directory (directories recurse by default).

Options:

- `--no-recursive` — scan only the top directory level
- `--verbose`, `-v` — detailed output
- `--format {human,json}` — output format (default `human`). `json` writes one
  machine-readable document to stdout; status/progress go to stderr.
- `--config <path>` — path to a `.dependably` config (or the deprecated
  `.dependably-check` alias) for validate mode; by default discovered by walking up
  from the target to the repo root.
- `--fail-on <key>=<value>` — CI gate (repeatable). Exit `1` when a rule trips:
  `severity=<critical|high|moderate|low|info>` trips at or above that level;
  `count=<N>` trips when total findings exceed `N`. Inert in `--imports` mode, which
  reports facts, not findings.
- `--modules <a,b,c>` — `--imports` only: emit just the sites whose top-level module is
  named. An emission filter for large trees; it never changes a site's facts, and every
  scanned file is still listed. `summary.imports` counts what was emitted, so it drops
  with the filter while `scanned`/`analyzed` stay put.
- `--remove-possible-reexports` — cleanup-mode opt-in: also remove imports flagged as
  possibly-intentional (see below). Off by default.
- `--version`, `--help`

### Examples

```bash
import-checker --check ./src               # analyze a project (recursive)
import-checker --cleanup myfile.py         # remove unused imports (creates myfile.py.backup)
import-checker --validate .                # validate packaging config in this repo
import-checker --check ./src --format json --fail-on severity=high
import-checker --imports ./src             # export import facts as JSON
import-checker --imports ./src --modules yaml,click
```

### Check-mode output

`--check` is quiet by default: a clean file prints nothing (pass `--verbose` to see every
file, including "No unused imports found"). A file with findings prints its unused
imports, real line-per-name, followed by a `run --cleanup` hint when any were found:

```
Analyzing: src/server.py
  Found 1 unused import:
    Line 12: json  (from typing)

Analysis complete:
  Files processed: 3
  1 unused import found
  2 files clean

Run 'import-checker --cleanup src' to fix (writes a .backup beside each modified file;
possibly-intentional imports are left in place unless --remove-possible-reexports is
also set).
```

### Possibly-intentional imports

An import that is never referenced by name can still be intentional: a module imported
purely to run its side effects at import time (e.g. a decorator that registers a
plugin/tool), or a package's re-exported public API, looks identical to dead code by
reference counting alone. `import-checker` downgrades these shapes to a separate
"possibly-intentional" category instead of calling them unused, and `--cleanup` never
removes them without the `--remove-possible-reexports` opt-in:

- imports in a package's `__init__.py` (overwhelmingly re-exports),
- a bare, dotted whole-module import (`import pkg.sub`) that is never attribute-accessed,
- a `from pkg import a, b, c` statement where **every** name (3 or more) is unused — the
  shape a plugin/tool-registry import takes, where each name exists only to trigger a
  decorator side effect, never to be referenced by its local identifier.

They are reported under the `possible-intentional-import` JSON `ruleId` (severity `low`,
vs. `unused-import`'s `high`) so CI/editor consumers can tell "clear dead code" apart from
"review before removing".

## Exit codes

| Code | Meaning |
| ---- | ------- |
| `0`  | Clean — no findings (also `--help` / `--version`, and every successful `--imports` run). |
| `1`  | Findings — unused imports, validation errors, or a tripped `--fail-on` gate. |
| `2`  | Usage error or an operational/internal error. |

`--validate` exits non-zero only on **errors**; warnings are reported but still pass.
Unpinned dependencies (no `==` pin in `requirements*.txt` or a `pyproject.toml`
dependency list) are **errors by default** — the cross-tool `pinned-versions` rule —
so a default run or pre-commit hook fails until versions are pinned. Relax it per
repo with `.dependably` (`"rules": { "pinned-versions": "warn" }` or `"off"`) or for
one run with `--rule pinned-versions:warn`.

## JSON output

`--format json` writes one object to stdout following the shared Dependably finding
schema, so every tool in the suite parses the same way:

```json
{
  "tool": "Dependably.pycheck",
  "toolVersion": "1.4.0",
  "schemaVersion": "1.0",
  "target": "src",
  "summary": {
    "scanned": 1,
    "findings": 1,
    "bySeverity": { "critical": 0, "high": 1, "moderate": 0, "low": 0, "info": 0 },
    "exitCode": 1
  },
  "findings": [
    {
      "severity": "high",
      "ruleId": "unused-import",
      "category": "lint",
      "message": "unused import: import os",
      "location": { "file": "src/x.py", "line": 1, "column": null },
      "remediation": "Remove the unused import."
    }
  ]
}
```

## Import facts (`--imports`)

`--imports` exports what your code imports, as data for another tool. It is the same
analysis `--check` runs — the imports of every file and whether each bound name is
referenced — published instead of judged. Nothing is written, nothing is gated: a
successful scan always exits `0`.

```bash
import-checker --imports ./src
import-checker --imports ./src --modules yaml,google   # only these top-level modules
```

pycheck reports **Python language facts only**. It knows nothing about distributions,
purls, SBOMs or vulnerabilities: mapping an import name to the distribution that ships
it (`PyYAML` → `yaml`) needs installed metadata and belongs to the consumer.

### Facts are not findings

An import site has no severity — "yaml is imported on line 3" is not a problem to fix —
so squeezing it into the findings envelope's `findings` array would be a lie, and would
let `--fail-on` gate CI on ordinary imports. `--imports` therefore emits a **sibling
document type**: the same envelope identity every Dependably tool shares (`tool`,
`toolVersion`, `schemaVersion`, `target`, `summary`), with `findings` replaced by
`imports`, and an explicit `documentType` discriminator so a consumer never has to guess
the payload from whichever key happens to be present. A document with no `documentType`
is a findings document (schema `1.0` predates the split, and the findings envelope is
unchanged).

### The document

For a directory holding this `app.py` — and a `broken.py` that does not parse:

```python
import google.genai
from yaml import safe_load


def load(path: "safe_load") -> None:
    print(safe_load(path), google.genai.Client())
```

```json
{
  "tool": "Dependably.pycheck",
  "toolVersion": "1.4.0",
  "schemaVersion": "1.0",
  "documentType": "imports",
  "target": ".",
  "summary": {
    "scanned": 2,
    "analyzed": 1,
    "unanalyzable": 1,
    "imports": 2,
    "exitCode": 0
  },
  "imports": [
    {
      "file": "app.py",
      "sites": [
        {
          "module": "google",
          "qualified": "google.genai",
          "line": 1,
          "kind": "import",
          "relative": false,
          "conditional": false,
          "bindings": ["google"],
          "referenced": ["google"],
          "reexported": [],
          "attributes": ["genai.Client"]
        },
        {
          "module": "yaml",
          "qualified": "yaml.safe_load",
          "line": 2,
          "kind": "from-import",
          "relative": false,
          "conditional": false,
          "bindings": ["safe_load"],
          "referenced": ["safe_load"],
          "reexported": [],
          "attributes": []
        }
      ]
    }
  ],
  "unanalyzable": [
    { "file": "broken.py", "kind": "file", "reason": "syntax error: invalid syntax (line 1)" }
  ]
}
```

`imports` lists **every file that was read**, sorted by path, each with its sites in
source order — a file that parsed and imports nothing is still listed, with an empty
`sites`, because "searched and imports nothing" and "never searched" are different
facts. The document is deterministic: the same tree produces the same bytes, on any
interpreter in the supported range, and nothing in it depends on filesystem iteration
order. (The one value that does vary by interpreter is `line`, below.)

One site per imported name (`from a import b, c` is two sites, `import a, b` is two):
that is what makes `qualified` well defined when the source module is bare.

`summary` counts what the document contains:

| Key | Meaning |
| --- | ------- |
| `scanned` | Paths the scan reached — always `analyzed + unanalyzable`. |
| `analyzed` | Files read and parsed; the length of `imports`. |
| `unanalyzable` | Entries in `unanalyzable` — files *and* directories. Non-zero means the search was incomplete. |
| `imports` | Import sites actually emitted, summed over every file. With `--modules` this is the **post-filter** count, so it always matches the document; `scanned` and `analyzed` are untouched by the filter. |
| `exitCode` | The process exit code, `0` for every successful scan. |

Each import site:

| Field | Meaning |
| ----- | ------- |
| `module` | Top-level module name (`import a.b.c` → `a`). For a **relative** import, the source exactly as written (`.`, `..pkg.sub`) — it names no distribution. |
| `qualified` | The first two dotted segments where they exist, else `module`. With a bare source the second segment comes from the import side (`from google import genai` → `google.genai`). Namespace packages (`google-*`, `opentelemetry-*`) share one top-level name across many distributions, so the two-segment form is what makes attribution possible. |
| `line` | 1-based line of that name — its own line in a multi-line `from x import (...)` on Python 3.10+; on 3.9, which has no per-alias position info, every name of such a statement reports the statement's opening line. This is the only field whose value depends on the interpreter; site *order* does not (it comes from the statement and the name's position within it, so a document diff across versions shows no reordering). |
| `kind` | `import`, `from-import`, or `dynamic` (`importlib.import_module("x")` / `__import__("x")` with a literal argument). |
| `relative` | `true` for `from . import x`. Reported and marked, not filtered — that call is the consumer's. |
| `conditional` | `true` when the import sits under `try:` or `if`. Real evidence, but it is how an *optional* dependency is used. |
| `bindings` | The names the statement binds. Empty for a dynamic import whose result is not assigned; `["*"]` for a star import, whose bound names are unknowable. |
| `referenced` | Which bindings are read in code — including from string forward-reference annotations (`def f(x: "Loader")`) and `typing.cast("Loader", x)`, which a scanner that masks string literals cannot see. Scope-aware: a parameter shadowing the name in an unrelated function is not a reference to the import. |
| `reexported` | Which bindings are declared public API, via `__all__` or a PEP 484 redundant alias (`from m import X as X`). **Separate from `referenced` on purpose** — they are different facts. A consumer that wants "used at all" takes the union. |
| `attributes` | The dotted attribute chains accessed on a binding, sorted: `yaml.safe_load(...)` → `["safe_load"]`, `google.genai.Client()` → `["genai.Client"]`, `a.b.c.run()` → `["b.c.run"]`. The **whole** chain, because for a dotted or namespace module the first segment is module path, not symbol — a consumer that matched a distribution to `qualified` (`google.genai`) strips that prefix and is left with `Client`. Only the maximal chain is recorded, never its prefixes. This is the symbol-level fact `--check` has no reason to keep. See the limits below before reading an empty list as a negative. |

`from __future__ import ...` is reported here (the facts export reports every import and
lets the consumer filter), unlike in `--check`, where it is skipped because it can never
be unused. A dynamic import whose argument is not a literal string is not reported:
there is no module name to report, and inventing one would be worse.

### What `attributes` does not cover

`attributes` records what is accessed **on the bound name**. A method called on an
*instance* of an imported class is not recorded:

```python
from bs4 import BeautifulSoup

soup = BeautifulSoup(html)
soup.find_all("a")             # attributes: []  — not ["find_all"]
BeautifulSoup(html).find_all("a")   # also attributes: []
```

Knowing that `find_all` belongs to `bs4` requires type inference, and a facts tool must
not guess: it would be reporting a conclusion, not a fact. The same applies to any chain
that runs through a call or a subscript (`yaml.loader(x).result` records `loader` and
stops there) — what the rest belongs to is a question about a *value*, not about the
import.

**So an empty or partial `attributes` is opaque, not a negative.** It means "no attribute
access on the binding was observed", never "that symbol is unused". A consumer that reads
absence here as evidence of non-use will produce wrong "not reachable" claims; the import
site itself, and its `referenced` flag, are the facts to rely on.

### `unanalyzable`

Every path the scan could not read appears in `unanalyzable` with a `kind` and a `reason`,
and is counted in `summary`. A scan that hits one still succeeds and reports everything
else.

```json
"unanalyzable": [
  { "file": "app/broken.py",  "kind": "file",      "reason": "syntax error: invalid syntax (line 12)" },
  { "file": "app/locked.py",  "kind": "file",      "reason": "unreadable: Permission denied" },
  { "file": "app/huge.py",    "kind": "file",      "reason": "analysis error: RecursionError" },
  { "file": "vendor",         "kind": "directory", "reason": "symlinked directory not followed" },
  { "file": "private",        "kind": "directory", "reason": "unlistable directory: Permission denied" }
]
```

`kind: "file"` reasons say how far the tool got — `unreadable:` (I/O), `syntax error:` /
`parse error:` (it would not parse), `analysis error:` (it parsed but was too deeply
nested to walk). `kind: "directory"` means a whole directory was not searched, so the
files inside it are in neither list.

This is the part that matters most: absence of evidence is only a negative if the search
actually ran. A path silently skipped would let a consumer conclude "nothing references
this" about code nobody read. Reasons never embed a machine-specific path, so the
document stays comparable across machines.

**What a directory scan does not look at**, so you can reason about what was not searched:

- **Symlinked directories are not followed** — a link can point outside the tree (a whole
  site-packages) or into a cycle, so the walk stops and reports it as a gap instead.
  Naming the symlink itself as the target (`import-checker --imports vendor`) scans it
  normally, so this is about the document being explicit, not about capability.
- **Hidden and vendored directories are excluded by policy** — any directory whose name
  starts with `.`, plus `venv`, `node_modules`, `site-packages` and `__pycache__` (the
  same exclusions `--check` applies). These are a deliberate, documented choice rather
  than a failure, so they are *not* listed in `unanalyzable`.
- **`--no-recursive`** scans the top level only; nothing below it is reported, because
  nothing below it was asked for.
- Only `.py` and `.pyw` files are picked up by a directory scan. A file named directly on
  the command line is read whatever its suffix.

## Validate mode and `.dependably`

In `--validate` mode the tool flags any pip index host that is neither a public default
(`pypi.org`, `files.pythonhosted.org`) nor allowlisted. Declare trusted private registries
once in a repo-root `.dependably` JSON file (the deprecated `.dependably-check` filename is
still read for the migration window, with a one-time stderr warning):

```json
{
  "common": { "allowedRegistryHosts": ["dependably.northwardlabs.ca"] },
  "pycheck": { "allowedRegistryHosts": [] }
}
```

The tool reads the union of `common.allowedRegistryHosts` and `pycheck.allowedRegistryHosts`
(the section key `python` is the deprecated alias, still read with a warning); other
top-level sections are ignored.

### Rules, exceptions, and the CI gate

`.dependably` is the shared, cross-tool config for the whole Dependably suite. Alongside
the registry allowlist, pycheck reads its own section (`pycheck`) plus `common` for:

- `rules` — per-rule severity (`error` / `warn` / `off`). `error` gates the run (exit 1),
  `warn` reports without gating, and `off` drops the rule's findings entirely (unlike an
  exception, which keeps the finding visible). The CLI `--rule ID:SEVERITY` flag
  (repeatable) overrides the file per rule for one run. Security findings (plaintext
  credentials, `--trusted-host`, untrusted indexes) are always hard errors and cannot be
  downgraded. Rule ids (`rules` speaks rule ids; `exceptions` match finding codes):

  | Rule id | Default | Applies to |
  | ------- | ------- | ---------- |
  | `pinned-versions` | error | Unpinned deps in `requirements*.txt` and `pyproject.toml` `[project]` dependency lists (`REQ_UNPINNED`, `PP_UNPINNED`) |
  | `valid-requirements` | per finding | All other `REQ_*` findings |
  | `valid-pyproject` | per finding | All other `PP_*` findings |
  | `valid-pip-conf` | per finding | All other `PIP_*` findings |
  | `unused-import`, `possible-intentional-import` | — | Lint rules (`--check`); not yet severity-configurable |

- `failOn` — the file form of the `--fail-on` CI gate (`{ "severity": ..., "count": ... }`).
  A CLI `--fail-on` overrides it.
- `exceptions` — targeted suppression of specific findings without disabling a rule or
  excluding whole files. Each entry needs a `rule` and a `reason`, plus at least one
  selector (`package`, `id`); a `package@version` suffix pins to an exact version, and an
  optional `expires: YYYY-MM-DD` date makes the exception inert (and warned about) after it
  passes. Suppressed findings are still reported (with `"suppressed": true` in JSON) but no
  longer gate the run.

```json
{
  "pycheck": {
    "failOn": { "severity": "high" },
    "exceptions": [
      { "rule": "REQ_UNTRUSTED_INDEX", "id": "REQ_UNTRUSTED_INDEX", "reason": "internal nexus" }
    ]
  }
}
```

`common` and `pycheck` are merged per the suite convention: scalars and `failOn` in the tool
section override `common`; list keys (`exclude`, `exceptions`, `allowedRegistryHosts`) union;
`rules` merge per rule-id.

## License

Apache-2.0 — see [LICENSE](LICENSE).
