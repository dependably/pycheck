# pycheck

Find and remove unused imports in Python files, and validate your committed packaging
config (`pyproject.toml`, `pip.conf`, `requirements*.txt`). Pure standard library — no
runtime dependencies — with AST-based analysis, safe backups, and machine-readable output
for CI.

[![Python versions](https://img.shields.io/badge/python-3.9%2B-blue.svg)](https://www.python.org/)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)

## Install

Requires Python 3.9 or later.

`Dependably.pycheck` is published to the **private Dependably registry**, never to public
PyPI, so an install has to name that index:

```bash
pip install --index-url https://dependably.northwardlabs.ca/simple/ Dependably.pycheck
```

Put the credentials in `~/.netrc` (`chmod 600`) rather than in the URL, or point
`PIP_CONFIG_FILE` at a `pip.conf` that sets the index once — see
[INSTALL.md](INSTALL.md) for both, and for installing from source.

This installs the `pycheck` command, with `import-checker` and
`python-import-checker` as backward-compatible aliases for the same entry point.

## Usage

```bash
import-checker [--check | --cleanup | --validate | --imports] <target> [options]
```

- `--check` — read-only analysis of unused imports (no changes)
- `--cleanup` — remove unused imports, writing a `.backup` beside each modified file
- `--validate` — validate committed packaging config under `<target>`
- `--imports` — export import facts as JSON for another tool (read-only, never a gate)

`<target>` is a `.py`/`.pyw` file or a directory (directories recurse by default).
A `--imports` directory scan also reads `.pyi` stubs — see
[what a directory scan does not look at](#unanalyzable).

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
  "toolVersion": "1.6.0",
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
unchanged). The identity keys are shared; their VALUES are not — `schemaVersion` is the
version of the document in hand, and the two types
[version independently](#schemaversion-what-moves-it-and-when).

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
  "toolVersion": "1.6.0",
  "schemaVersion": "1.1",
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
          "attributes": ["genai.Client"],
          "imported": "google.genai",
          "bareUse": []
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
          "attributes": [],
          "imported": "safe_load",
          "bareUse": ["safe_load"]
        }
      ],
      "dynamicResolution": []
    }
  ],
  "unanalyzable": [
    {
      "file": "broken.py",
      "kind": "file",
      "reason": "syntax error: invalid syntax (line 1)",
      "code": "syntax-error"
    }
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
that is what makes `qualified` well defined when the source module is bare. Each file
entry also carries `dynamicResolution` — the ways that file reaches a module's contents
without naming them in an import statement — described [below](#dynamic-resolution).

The document only ever grows. Every field released in 1.4.0 keeps its name, its meaning
and its position; `imported`, `bareUse` and `dynamicResolution` (1.5.0) were appended
after them, so a consumer written against the earlier shape reads the same values from
the same keys.

#### `schemaVersion`: what moves it, and when

`schemaVersion` describes the **document**, not the tool, and it is `MAJOR.MINOR`:

- **MINOR** — the document only grew. A new key, a new member of an open set (another
  `unanalyzable` `code`), a new optional payload: everything released earlier keeps its
  name, its value and its position. A consumer written against a lower minor of the same
  major reads exactly the facts it always did, so the right response to a higher minor is
  to note it and carry on.
- **MAJOR** — something released was removed, renamed, moved or changed meaning. A
  consumer written against an older major cannot read this document correctly and should
  refuse it rather than guess.
- Neither moves for a change in **coverage or accuracy** — which files are scanned, which
  shapes are recognised. That is what the tool's own version is for. `pycheck 1.5.0` says
  what the tool is; `schemaVersion` says what the document is.

**The two document types version independently**, and `documentType` says which one you
are holding. The findings document is at `1.0` and has not moved, because its payload has
not changed; the imports document is at `1.1` (the `unanalyzable` `code` field). They
share an envelope *identity*, not a payload — one number covering both would have to move
whenever either payload grew, which would tell every findings consumer that something had
changed when nothing had, and a reader still could not say what the new number meant
without checking `documentType` first. A document with no `documentType` is a findings
document at schema `1.0`.

Read the pair, gate on the major:

```python
major, _, minor = doc["schemaVersion"].partition(".")
if doc.get("documentType") != "imports" or major != "1":
    raise SomeError("not an imports document this build understands")
if int(minor) > 1:
    note("newer pycheck facts schema; reading the fields this build knows")
```

`--imports` shipped in 1.4.0 at schema `1.0` and grew in 1.5.0 without the number moving;
that is the gap this rule closes, and it is why a consumer of a 1.4.0/1.5.0 document has
to probe for key presence rather than compare versions.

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
| `imported` | The name the SOURCE module gives what this site binds, exactly as the statement spells it: the symbol for a from-import (`from a.b import c as d` → `c`), the whole dotted path for a plain one (`import a.b.c` → `a.b.c`, where `qualified` stops at `a.b`), the literal for a dynamic one. `bindings` is what THIS file calls it; the pair is the alias relation. Without it `from a.b import c as d` and `from a import c as d` have identical facts, and the module's own name for the binding is in no field. |
| `bareUse` | Which bindings are read WITHOUT being the base of an attribute chain — `register(yaml)` or `getattr(yaml, name)`, not `yaml.load(...)`. Always a subset of `referenced`. It is the "handed to something that can reach anything in the module" signal, and `attributes` cannot carry it: that list records the accesses, not the read. Calling the binding counts (a call reads the object first), which for a from-imported symbol is the use itself. A string forward reference does not: it names one symbol and passes the module nowhere. |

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

### Dynamic resolution

A module's contents can be reached without naming them in an import statement. The AST
sees these trivially and nothing else in the document can show them, so each file entry
carries a `dynamicResolution` list — present and empty when a file does none, because
"searched and found none" is a different fact from "never looked".

```python
import importlib
import yaml
from google import genai


def configure(monkeypatch, settings, name):
    monkeypatch.setattr(yaml.loader, "Loader", yaml.SafeLoader)
    getattr(genai, name)
    getattr(settings, name)
    importlib.import_module(name)
    exec(source)
```

```json
"dynamicResolution": [
  { "kind": "setattr",       "handle": "yaml",  "attribute": "loader", "line": 7 },
  { "kind": "getattr",       "handle": "genai", "attribute": null,     "line": 8 },
  { "kind": "import_module", "handle": null,    "attribute": null,     "line": 10 },
  { "kind": "exec",          "handle": null,    "attribute": null,     "line": 11 }
]
```

Line 9 produces nothing: `settings` is a parameter, not an import. Line 8 also makes
`genai` a `bareUse` of its site — handing a module to `getattr` is handing it somewhere
whole — while line 7 does not, because `yaml.loader` is an attribute chain and lands in
that site's `attributes` instead.

| Field | Meaning |
| ----- | ------- |
| `kind` | The callable as the source spells it, from a closed set: `getattr`, `setattr`, `delattr`, `globals`, `locals`, `vars`, `exec`, `eval`, `import_module`, `__import__`. A spelling, not a category invented here. |
| `handle` | The bound name whose contents are being reached (`yaml`), or `null` when this analysis cannot attribute one. `null` is a fact — "this file evaluates source it never names", "this file resolves a target it computes" — not a missing value. |
| `attribute` | The dotted remainder when the handle was reached through one (`getattr(yaml.loader, ...)` → `"loader"`), else `null`. Spelled exactly like an `attributes` entry, so the two join without a second grammar. |
| `line` | 1-based line of the call. |

**Records are per FILE, and `handle` is joined by NAME.** A record is not an import site:
it has no module, and several of the shapes name no handle at all. The handle it does name
may have been bound by a different site in the same file — or by more than one — so the
consumer joins `handle` against each site's `bindings`, rather than the document
asserting a containment it cannot know. The file is the smallest scope in which the name
means anything, so it is the scope the list hangs off.

What is reported, and what deliberately is not:

- **`getattr` / `setattr` / `delattr`** are reported when the FIRST ARGUMENT is a name (or
  dotted name) this file imported. The receiver is ignored, so the method spelling
  `monkeypatch.setattr(yaml.loader, "Loader", stub)` — the common pytest idiom — is caught.
  `getattr(self, name)` and `getattr(settings, name)` are not reported at all: a handle the
  file never imported implicates no import, and naming it would invite a consumer to match
  it against an unrelated distribution. Neither is a first argument that is not a plain
  dotted name (`getattr(load(), name)`) — what it resolves on is a question about a value.
- **A first argument written as a STRING is reported for the method spelling**, when it
  names a module this file imported: `monkeypatch.setattr("yaml.load", stub)` records
  `{"kind": "setattr", "handle": "yaml", "attribute": null}`. It reaches into `yaml`
  exactly as the dotted-name form does. **`attribute` is `null` and the rest of the string
  is not split**, because where the path to the object stops and the resolved symbol
  starts is the *callee's* convention — pytest's two-argument form puts the symbol last —
  and splitting on it would publish the resolved symbol under a key that means something
  else (see the bullet on `getattr`'s literal symbol, below). The BUILTIN spelling is
  *not* reported: `setattr("yaml.load", stub)` sets an attribute on a `str` and reaches
  nothing in `yaml`, so a record there would name a handle the line provably does not
  touch. A string that names no module this file imported
  (`monkeypatch.setattr("requests.get", stub)`) is not reported either — the same gate as
  every other shape.
- **The string may spell the module the way the SOURCE does, and `handle` is still the
  BOUND name.** `import yaml as y` binds `y`, but `"yaml.load"` is the string pytest
  actually resolves — it goes through the import system, not through this file's
  namespace — so both `"yaml.load"` and `"y.load"` record `handle: "y"`. The bound name is
  what a consumer joins against a site's `bindings`, so reporting the string's own head
  would leave that join matching nothing, which is narrower than naming no handle at all
  and silently so. A dotted binding is matched on the whole prefix, not the head:
  `import yaml.loader as yl` is reached by `"yaml.loader.Loader"` and not by `"yaml.load"`
  (that names the parent package, whose contents are not what `yl` is). When two names
  bind one module the first in source order is reported — same module object, same facts
  through either. A `from yaml import safe_load` is **not** matched this way: it binds a
  symbol, and patching `"yaml.load"` does not reach the contents of `safe_load`. That last
  one is a gap, not a finding that the line reaches nothing.
- **A string target with no dot is reported**, and names the whole module:
  `monkeypatch.setattr("yaml", stub)` records `{"handle": "yaml", "attribute": null}`,
  exactly as the dotted-NAME form `getattr(yaml, x)` beside it always has. It is the
  loudest reading of the line, and refusing it would mean encoding the callee's own
  argument validation (pytest rejects a dotless target), which this document does nowhere
  else.
- **A string target this analysis cannot READ is reported with `handle: null`** —
  `monkeypatch.setattr(f"yaml.{name}", stub)`, `mp.setattr("ya" + "ml.load", stub)`,
  `"yaml.%s" % name`, `"yaml.{}".format(name)`. Same answer as a computed
  `import_module(x)` below, and for the same reason: the shape is present and
  names nothing this analysis can attribute, which is a fact — reporting it nowhere would
  let a consumer read an empty `dynamicResolution` as "this file resolves nothing at
  runtime". The literal half of an f-string is deliberately **not** guessed into a handle;
  half the name is computed, and a caveat narrowed to a partly-read name is narrower than
  the whole-file one `null` asks for. Only a first argument the AST shows to BE a string
  counts — a first argument that is merely an expression (`mp.setattr(obj, "attr",
  value)`) is far more often an ordinary object being patched, and is still not reported.
  **The list of readable string shapes is open**: a string bound to a name first
  (`target = f"yaml.{x}"` then `mp.setattr(target, stub)`) is not a shape the call site
  shows to be a string, and is reported nowhere.
- **A string target does not make the binding `referenced` or `bareUse`.** No expression
  reads the module, so the site's own facts are unmoved; the record is the fact, and it is
  joined to the site by NAME like every other record.
- **`globals()[...]` / `locals()[...]` / `vars()[...]`** are reported in their subscripted
  form, with no handle; `vars(yaml)[...]` names one. An unsubscripted `globals()` handed
  somewhere else is a question about a value, and `obj.vars()[...]` is somebody else's
  method.
- **`exec(...)` / `eval(...)`** are reported with no handle: the names they resolve are
  inside a string this analysis never parses. Only the bare-name call, so a `df.eval(...)`
  is not reported.
- **A computed `importlib.import_module(x)` / `__import__(x)`** is reported with no handle.
  A literal argument is already a `dynamic` import SITE with a module name; a computed one
  has no module name to report, and used to be reported nowhere at all.
- **The symbol a `getattr` resolves is not reported, even when it is a literal.**
  `getattr(yaml, "load")` records the handle, not `"load"`. The handle is the fact: a
  literal name in one call says nothing about the computed call next to it, and a consumer
  narrowing to it would under-report exactly where this document must not.
- A record carries no `conditional` flag. Whether the call sits under `try:`/`if` is a fact
  about the statement, not about what it resolves.

`--modules` does not filter `dynamicResolution`: its records name a binding rather than a
module, and the handle-less ones name nothing a module filter could match, so filtering
would make a narrowed view look quieter than the facts warrant.

### `unanalyzable`

Every path the scan could not read appears in `unanalyzable` with a `kind`, a human
`reason` and a machine-stable `code`, and is counted in `summary`. A scan that hits one
still succeeds and reports everything else.

```json
"unanalyzable": [
  { "file": "app/broken.py", "kind": "file",      "reason": "syntax error: invalid syntax (line 12)", "code": "syntax-error" },
  { "file": "app/locked.py", "kind": "file",      "reason": "unreadable: Permission denied",          "code": "unreadable" },
  { "file": "app/huge.py",   "kind": "file",      "reason": "analysis error: RecursionError",         "code": "analysis-error" },
  { "file": "vendor",        "kind": "directory", "reason": "symlinked directory not followed",       "code": "symlinked-directory" },
  { "file": "private",       "kind": "directory", "reason": "unlistable directory: Permission denied","code": "unlistable-directory" }
]
```

**Branch on `code`, read `reason`.** The two answer different questions and only one of
them is a contract. `reason` is prose for a person and carries the interpreter's own
message, so its wording can change between releases. `code` is a closed, stable set —
this is the same bar the findings document's `ruleId` registry sets, and `unanalyzable`
is exactly the field a consumer's degradation handling is written against.

| `code` | `kind` | What happened |
| ------ | ------ | ------------- |
| `unreadable` | `file` | The bytes could not be read (I/O, permissions). |
| `syntax-error` | `file` | `ast.parse` rejected it as Python — the reason names the line. |
| `parse-error` | `file` | `ast.parse` failed some other way (null bytes, pathological nesting). |
| `analysis-error` | `file` | It parsed; extracting the facts failed (e.g. too deeply nested to walk). |
| `internal-error` | `file` | A defect in pycheck, reported rather than raised — a file is never dropped to hide one. |
| `symlinked-directory` | `directory` | A symlinked directory the walk did not follow. |
| `unlistable-directory` | `directory` | A directory the walk could not list. |

`kind: "directory"` means a whole directory was not searched, so the files inside it are
in neither list. The set of codes only ever grows, and a new one arrives with a
`schemaVersion` MINOR bump — treat an unrecognised code as "this path was not analyzed",
which is the fact every entry in this list carries.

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
- **A `--imports` directory scan reads `.py`, `.pyw` and `.pyi`.** A stub's imports are
  facts like any other module's, and a distribution referenced only from one used to be
  in no list at all — not in `imports`, not in `unanalyzable`, and in no count, which is
  silence rather than a negative. `--check` and `--cleanup` still read `.py`/`.pyw`
  alone, deliberately: cleanup rewrites the files it picks up, and a stub is not a file
  this tool may edit. A stub beside its implementation means both are listed, each with
  its own sites — they are two files, and the document reports files.
- A file named directly on the command line is read whatever its suffix.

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
