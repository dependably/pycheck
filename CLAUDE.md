# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Python Library Checker - A tool to analyze Python files for unused imports and
optionally clean them up, plus validate committed packaging config artifacts.

**Core functionality:**
1. **Check mode** (`--check`): Read-only analysis of unused imports
2. **Cleanup mode** (`--cleanup`): Remove unused imports from files (with backups)
3. **Validate mode** (`--validate`): Validate committed config artifacts
   (`pyproject.toml`, `pip.conf`/`pip.ini`, `requirements*.txt`)
4. **Imports mode** (`--imports`): Read-only JSON export of import *facts* for
   other tools — no findings, no gate

Pure standard library at runtime — no external dependencies. Requires Python 3.9+.

## Architecture

- `src/checker.py` - CLI entry point and the AST-based import checker
  (`ImportChecker`, `ImportInfo`, `_NameReferenceVisitor`). Handles arg parsing,
  file/directory traversal, and `--check`/`--cleanup`/`--validate`/`--imports`
  dispatch. `main()` is the entry point exposed as the `import-checker` console
  script. `display_path` and `discover_python_files` are module-level (the
  `ImportChecker` methods delegate) so every mode prints paths and picks files
  the same way.
- `src/import_facts.py` - The `--imports` export: `collect_file_facts` (per-file
  sites), `collect_dynamic_resolution` (per-file `getattr`/`exec`/computed-import
  records), `collect_imports` (scan + `unanalyzable`), `build_imports_report`
  (the document), `run_imports` (the mode). Reuses `checker`'s forward-reference
  and scope analysis rather than re-deriving it.
- `src/validators/` - The `--validate` package:
  - `runner.py` - discovers config artifacts under the target and runs the
    matching validator; prints a per-file report and returns the exit code.
  - `pyproject_validator.py`, `pip_conf_validator.py`,
    `requirements_validator.py` - one validator per artifact type.
  - `result.py` - `ValidationResult` plus the error/warning finding types.
  - `_pep508.py` - minimal PEP 508 requirement parsing shared by the validators.

The package supports both the flat layout (tests put `src/` on `sys.path`, so
sibling modules import as `validators.*`) and the installed-wheel layout
(`src.validators.*`). `checker.py` lazily imports the runner — and
`import_facts` — under a try/except to handle both; the lazy import is also what
keeps `import_facts` (which imports from `checker`) out of an import cycle. Both
flat module names are listed in the `[[tool.mypy.overrides]]` block, so a new
sibling module must be added there too.

## Development Commands

**Running the tool:**
```bash
python src/checker.py --check <file_or_directory>      # read-only analysis
python src/checker.py --cleanup <file_or_directory>    # remove unused imports
python src/checker.py --validate <dir>                 # validate config artifacts
python src/checker.py --imports <file_or_directory>    # export import facts (JSON)
```

**Quality gates (mirror CI in `.gitlab-ci.yml`):**
```bash
black --check src/ tests/
flake8 src/ tests/
mypy src/
python -m pytest tests/ --cov=src --cov-report=term

# Dogfood the tool on this repo (matches the CI unit-tests job)
python src/checker.py --check src/      # src/ only; fixtures carry unused imports on purpose
python src/checker.py --validate .
```

## Implementation Notes

**Import analysis:**
- Parses files with the `ast` module; never executes target code
- Tracks loaded names via `_NameReferenceVisitor`; an import is "used" if its
  name (or alias) is referenced, re-exported through `__all__`, or marked as an
  intentional re-export via a PEP 484 redundant alias (`from m import X as X` /
  `import mod as mod`, honoured by ruff/mypy/pyright)
- Distinguishes `import module` (matches dotted base) from
  `from module import name` (tracks individual names; partial removal supported)
- `from __future__ import ...` is skipped (compiler directives, never "unused")
- Cleanup preserves formatting, handles parenthesized/backslash-continued
  statements, keeps inline comments, and writes a `.backup` before modifying
- `ImportInfo.line_number` is the *statement's* opening line (cleanup's rewrite
  logic keys off it); `ImportInfo.name_line` is the individual name/alias's own
  physical line (its `ast.alias.lineno`, falling back to the statement line on
  Python 3.9, which predates per-alias position info) and is what reports/JSON
  `location.line` show — a multi-line `from x import (a, b, c)` no longer
  blames every name on the opening `(` line
- `_classify_intentional_imports` downgrades unused imports that look like a
  deliberate side-effect/re-export (an `__init__.py`, a dotted whole-module
  `import pkg.sub` never attribute-accessed, or a `from pkg import ...`
  statement that is entirely unused across >= 3 names) to a separate
  `possible-intentional-import` finding; `--cleanup` never removes these
  without the `--remove-possible-reexports` opt-in — see moonlitlabs/pycheck#26

**Import facts (`--imports`, `src/import_facts.py`):**
- **Facts are not findings.** An import site has no severity, so it must never
  enter the shared envelope's `findings` array (where `--fail-on` would gate CI
  on ordinary imports). The mode emits a *sibling document type*: the envelope's
  identity fields (`tool` / `toolVersion` / `schemaVersion` / `target` /
  `summary`) with `findings` replaced by `imports`, plus an explicit
  `documentType` discriminator so a consumer never infers the payload from
  whichever key is present. The findings envelope is deliberately unchanged —
  no `documentType` means "findings document" (schema `1.0` predates the split).
  Sibling tools growing their own facts documents should follow this shape
  rather than inventing a second envelope.
- **The two documents version INDEPENDENTLY, and `schemaVersion` describes the
  DOCUMENT, not the tool.** `checker.SCHEMA_VERSION` is the findings document's
  (still `1.0`, because that payload has not changed);
  `import_facts.FACTS_SCHEMA_VERSION` is the facts document's (`1.1`, for the
  `unanalyzable` `code` field). They share an envelope identity, not a payload,
  so one number would have to move whenever either payload grew — telling every
  findings consumer something changed when nothing did, and still unreadable
  without `documentType`. MINOR = purely additive (read it, note it, proceed);
  MAJOR = something released was removed, renamed, moved or changed meaning
  (refuse rather than guess); NEITHER moves for coverage or accuracy alone —
  that is the tool's own semver. 1.4.0 and 1.5.0 both grew this document while
  the number stayed at `1.0`, which is exactly why sbom-reach's
  "newer minor ⇒ note and proceed" arm was structurally unreachable and it had
  to probe for key presence instead. The rule is stated in `readme.md` beside
  the document spec; bump the minor in the same commit as the field.
- **`--imports` reads `.pyi` stubs; the rewriting modes do not.** `FACTS_SUFFIXES`
  (`checker.py`) is `PYTHON_SUFFIXES` plus `.pyi`, passed to
  `discover_python_files` only from `import_facts._discover`. A stub's imports are
  facts like any other module's, and leaving them out put a file in NEITHER list and
  in no count -- silence, the one outcome this document must not produce. The set is
  separate rather than widened because `--cleanup` edits every file discovery hands
  it, and "unused" in a stub means something else entirely. A stub beside its
  implementation is simply a second file entry: the document reports files.
- **`unanalyzable` is load-bearing, not an afterthought.** A path that could not
  be read or parsed lands there with a `kind`, a human `reason` and a stable
  `code`, and is counted in `summary`; the scan survives it and reports the rest. Absence of evidence is
  only a negative if the search ran — a silently skipped path would let the
  consumer claim "nothing references this" about code nobody read. Reasons carry
  no machine-specific path (a `SyntaxError`'s `msg` + `lineno`, never
  `str(exc)`). **`code` is the half a consumer branches on and `reason` is the
  half a person reads**: the prose carries an interpreter message and may be
  reworded, so the closed `UNANALYZABLE_CODES` set exists to keep degradation
  handling off `reason.startswith(...)` — the findings document's `ruleId`
  registry is the bar. Both halves are chosen where the failure happens
  (`UnanalyzablePath`, returned by `analyze_file` and passed through
  `discover_python_files`'s `on_skip`), never re-derived from the prose
  downstream; `code` is APPENDED after `reason`, so an older consumer reads an
  unchanged entry. `analyze_file` guards all three steps (read / parse / extract) so
  it can never raise past its own contract: a file that parses but is too deeply
  nested to walk is `analysis error: RecursionError`, never "analyzed, imports
  nothing". Those arms are pinned by patched tests rather than by whichever
  interpreter happens to raise what (3.12 reclassified null bytes as a
  `SyntaxError`, which left the `parse error` arm covered only on 3.9–3.11).
- **A DIRECTORY the walk could not open is `unanalyzable` too**
  (`kind: "directory"`). `Path.glob`, the original discovery, is SILENT here: it
  swallows the `OSError` from an unlistable directory and never descends a
  symlinked one, so those files vanished from both lists and the consumer saw a
  clean "no import of X". `discover_python_files` now walks with
  `os.walk(onerror=...)` and takes an optional `on_skip`; `--check`/`--cleanup`
  pass no callback and get byte-identical file lists (verified against the
  pre-change implementation, on this repo and on an adversarial tree).
  Symlinked directories are deliberately NOT followed — a link can leave the
  tree or cycle — they are reported instead, and naming one as the target scans
  it normally. Hidden/vendored exclusions stay policy, so they are not reported;
  the readme lists them so a consumer knows what was not searched.
- **Determinism is a contract**: files sorted by path (`discover_python_files`),
  `unanalyzable` sorted by path (skipped directories arrive in walk order),
  attributes sorted, and sites in SOURCE order — keyed by the statement's line
  plus the name's position within it, never by the reported `line`. `line` is
  the one interpreter-dependent value (3.9 has no per-alias lineno), so sorting
  on it made the array order differ between 3.9 and 3.10+ for the same file.
  Never emit in AST-walk or filesystem order.
- One site per imported *name* (`from a import b, c` is two sites): that is what
  makes `qualified` — the first two dotted segments, built from the import side
  when the source is bare — well defined. Namespace packages (`google-*`,
  `opentelemetry-*`) share a top-level name across distributions, so a bare
  `module` is not enough for the consumer to attribute correctly.
- `referenced` and `reexported` stay SEPARATE (a consumer wanting "used at all"
  unions them). `__all__` entries also land in the scope model's `protected`
  set, so `_Usage` subtracts them — otherwise a re-export would masquerade as a
  reference.
- **`attributes` records the FULL dotted chain** accessed on a binding
  (`_record_chain`): `yaml.load` → `load`, but `google.genai.Client` →
  `genai.Client` and `a.b.c.run` → `b.c.run`. Truncating to the first segment
  (the original bug, caught by running the mode against a real tree) answers no
  symbol-level question for a dotted or namespace module — `genai` is module
  path, not a symbol, and `google-genai` is exactly the distribution whose
  symbols a consumer needs to ask about. Only the maximal chain is kept;
  prefixes are marked consumed, so `genai` is not recorded beside `genai.Client`.
- **`attributes` deliberately stops at a call or a subscript**, so a method
  called on an *instance* (`BeautifulSoup(html).find_all(...)`, or the far
  commoner `soup = BeautifulSoup(html)` then `soup.find_all(...)`) is NOT
  recorded: attributing `find_all` to `bs4` needs type inference, which a facts
  tool must not guess at — that publishes a conclusion as a fact. Recording it
  in a separate field was considered and rejected: the assigned-variable form
  needs the same inference, so the field would be silently partial, which is the
  exact failure this document exists to avoid. The limitation is stated in the
  module docstring and the readme instead — **an empty `attributes` is opaque,
  never a negative.** If that ever changes, it must cover both forms or name the
  one it does not.
- **`bareUse` is the read `attributes` cannot show.** A binding read without
  being the base of an attribute chain (`register(yaml)`, `getattr(yaml, n)`,
  or a call of a from-imported symbol) is handed somewhere whole, so it reaches
  anything in the module. `_ReferenceCollector` marks the base Name of every
  recorded chain (`_chain_bases`, filled by `_record_chain`, which always runs
  on the outermost `Attribute` BEFORE the walk descends to the base — parent
  before child); a load that is not one of those is bare. Always a subset of
  `referenced`, so the same scope resolution decides whether the read belongs to
  the import at all. String forward references are NOT bare: an annotation names
  one symbol and passes the module nowhere.
- **`imported` is the source module's own name for the binding.** `alias.name`
  as written: the symbol for a from-import, the whole dotted path for a plain
  one (`import a.b.c` → `a.b.c`, where `qualified` stops at `a.b`), the literal
  for a dynamic one. Without it `from a.b import c as d` and `from a import c as
  d` have identical facts and the consumer re-reads raw source to recover `c`.
- **`dynamicResolution` is PER FILE and joined by NAME.** `getattr`/`setattr`/
  `delattr` on an imported handle, a `globals()`/`locals()`/`vars()` subscript,
  `exec`/`eval`, and a COMPUTED `import_module`/`__import__` (the literal form
  is a `dynamic` site already). A record is not an import site — it has no
  module, and several shapes name no handle at all, which is reported as
  `handle: null` rather than omitted ("names nothing" ≠ "not present"). The
  handle it does name may have been bound by a different site of the same file,
  so attribution is by NAME against `bindings`, never by containment. The
  handle comes from the FIRST ARGUMENT, so the pytest method spelling
  (`monkeypatch.setattr(yaml.loader, ...)`) is caught and the receiver is
  irrelevant; a handle the file never imported (`getattr(self, n)`,
  `getattr(settings, n)`) is not reported at all, or a consumer matching per
  handle would implicate an unrelated distribution. **A first argument written
  as a STRING resolves too, for the METHOD spelling only**
  (`monkeypatch.setattr("yaml.load", stub)` -> `handle: "yaml"`): it names a
  handle the file DID import, so its silence was a hole in the gate rather than
  the gate working. The builtin spelling is NOT reported — `setattr("yaml.load",
  x)` sets an attribute on a `str` and reaches nothing in `yaml`, so a record
  would invent a fact about the line — and the string's tail is NOT split into
  `attribute`: where the object path stops and the resolved symbol starts is the
  callee's convention (pytest's two-argument form puts the symbol last), not a
  Python fact, and publishing the tail would smuggle in the resolved symbol the
  next sentence refuses. A string target moves no site's `referenced`/`bareUse`:
  nothing reads the module. **The string names the module the way the SOURCE
  does at least as often as the way this file does, and `handle` is the BOUND
  name either way** (`_module_bindings`): `import yaml as y` binds `y` while
  `"yaml.load"` is the string pytest actually resolves, and matching the head
  against bound names alone reported `"y.load"` — which resolves nowhere — and
  said nothing about `"yaml.load"`, withholding a record on a file that plainly
  imported the distribution (invariant 1's direction, caught by adversarial
  review). Reporting the string's own head instead would be worse than silence:
  `handle` is joined by NAME against a site's `bindings`, so a handle no site
  bound narrows the consumer's join to nothing. A dotted binding matches on the
  whole PREFIX (`import yaml.loader as yl` is reached by `"yaml.loader.X"`, not
  by `"yaml.load"`), only `import`/`dynamic` sites are eligible (a from-import
  binds a SYMBOL, and patching `yaml.load` does not reach `safe_load` — a named
  gap, not a claim that the line reaches nothing), and a module bound twice is
  named by the first binding in source order. **A string with no dot IS
  reported** (`mp.setattr("yaml", stub)` -> `handle: "yaml"`): it names the whole
  module, the loudest reading, and refusing it would mean encoding pytest's own
  argument validation. **A string this analysis cannot READ — an f-string, a
  concatenation, `%`, `.format()`/`.join()` — is reported with `handle: null`**,
  the same answer a computed `import_module(x)` gets: the shape is present and
  names nothing attributable, and silence would let a consumer read an empty
  `dynamicResolution` as "resolves nothing at runtime". The literal half of an
  f-string is NOT guessed into a handle (half the name is computed, and
  narrowing a caveat is the one-way dangerous direction); only a first argument
  the AST shows to BE a string counts, because `mp.setattr(obj, "attr", v)` is
  far commoner and implicates no import. That shape list is OPEN — a string
  bound to a name first is reported nowhere. `exec`/`eval`/`globals` and
  friends match only the bare-name call (`df.eval(...)` is somebody else's
  method), and records sort by (line, column) so the list never rides AST-walk
  order. The literal symbol of `getattr(yaml, "load")` is deliberately NOT
  reported: the handle is the fact, and narrowing to a literal under-reports
  wherever a computed call sits beside it.
- **Additive only.** Consumers are written against this document, so 1.5.0's
  three fields were APPENDED (`imported`, `bareUse` on a site;
  `dynamicResolution` on a file entry) with every 1.4.0 field keeping its name,
  value and position. `filter_modules` carries `dynamicResolution` through
  unfiltered — its records name a binding, not a module, and dropping the
  handle-less ones would make a narrowed view look cleaner than the facts.
- The mode reports; it never gates. Exit 0 whenever the scan ran, unanalyzable
  files included; `--fail-on` is inert. `--modules A,B,C` filters what is
  emitted, never the facts — every scanned file stays listed.
- Scope boundary: pycheck reports Python language facts only. Distributions,
  purls, SBOMs, vulnerabilities and reachability belong to the consumer.

**CLI conventions:**
- `--check`/`--cleanup`/`--validate`/`--imports` are a required
  mutually-exclusive group
- `--check` exits non-zero when unused imports are found (lints/gates CI/hooks)
- `--validate` exits non-zero only on errors; warnings (e.g. unpinned deps) pass
- Directory scans recurse by default; `--no-recursive` limits to the top level
  (there is no `--recursive` flag — it was a dead `default=True` no-op, removed)
- `--fail-on <key>=<value>` is the suite-canonical CI gate (repeatable), parsed
  by `parse_fail_on` and evaluated by `gate_trips` in `checker.py`:
  `severity=<critical|high|moderate|low|info>` trips on any finding at/above the
  level (internal `error`->`high`, `warning`->`moderate`); `count=<N>` trips when
  findings exceed N. A malformed rule is an argparse usage error (exit 2). The
  gate is **additive**: it can only escalate an otherwise-clean run (exit 0) to a
  finding (exit 1) — it never relaxes the default `--check`/`--validate` gates.
  `run_validators` takes a `fail_on` kwarg so the gate also applies in `--validate`.
- `--check` is quiet by default: a clean file prints nothing (`--verbose` restores
  the per-file stream); `run()`'s summary reports the clean-file count and, when
  findings > 0, a `run --cleanup` hint. Paths print relative to the cwd when
  possible (`display_path`), matching the JSON envelope's `target`.
- `--remove-possible-reexports` opts `--cleanup` into also removing imports
  flagged `possibly_intentional` (see above); off by default.