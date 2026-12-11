# Changelog

All notable changes to `pycheck` are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.6.2] - 2026-12-10
### Fixed
- **The GitHub workflow's test matrix runs on `ubuntu-24.04`.** `ubuntu-latest` moved to
  26.04, which has no Python 3.9 build for `setup-python`, so the 3.9 leg failed before
  running a test and took the `build` and `release` jobs with it. That is why v1.6.1 has
  no GitHub Release; the package itself was published to the Dependably registry.

## [1.6.1] - 2026-12-10
### Added
- **The SBOM is also published to Dependably** from the default branch
  (`sbom-publish-dependably`), beside the existing Dependency-Track upload. It needs a
  `DEPENDABLY_SBOM_TOKEN` with the SBOM upload scope; until that is confirmed the job is
  allowed to fail, so a missing token is a visible warning rather than a silent skip.

### Changed
- **The GitHub mirror is now a chain of signed squash commits.** The public repository
  requires signed commits on every branch, and GitLab's history is unsigned, so the plain
  `git push` in `publish-github` was being rejected. The job now runs
  `ci/mirror-to-github.sh`, which writes the release commit's tree as one SSH-signed
  commit on top of GitHub's `main` (with a `GitLab-Source:` trailer naming the GitLab
  commit) and a signed annotated tag at that commit. The trees match GitLab's; the commit
  SHAs do not. Only the tag being released is mirrored, where `--tags` used to push all
  of them, and the token no longer sits in the remote URL.
- **The GitHub release workflow no longer has a PyPI upload step.** It was skipped unless
  a `PYPI_API_TOKEN` secret existed, and pycheck is published to the private Dependably
  registry only, so the step could do nothing except publish somewhere it should not.
  The GitHub Release, the build provenance and the signed SBOM are unchanged.


## [1.6.0] - 2026-09-15
### Added
- **A stable `code` on every `unanalyzable` entry**, beside the existing human `reason`:
  `unreadable`, `syntax-error`, `parse-error`, `analysis-error`, `internal-error`,
  `symlinked-directory`, `unlistable-directory` (`import_facts.UNANALYZABLE_CODES`, and a
  table in the readme). The reason prefixes were conventional and documented but not
  machine-stable, so a consumer classifying a gap had to string-match prose that carries
  an interpreter message. `code` is appended after `reason`, and both halves are chosen
  where the failure happens rather than recovered from the text downstream.
- **`--imports` reads `.pyi` stubs.** A directory scan picked up `.py`/`.pyw` only, so a
  stub landed in NO list — not `imports`, not `unanalyzable`, and in no count: a tree of
  `app.py` + `broken.py` + `stub.pyi` reported `"scanned": 2`. That is silence, and a
  consumer reading "nothing imports X" off a document that never looked at the file where
  X is referenced draws exactly the negative this document exists to prevent. Stubs are
  read through a SEPARATE suffix set (`FACTS_SUFFIXES`), so `--check` and `--cleanup`
  discover the same files they always did — cleanup rewrites what it picks up, and a stub
  is not a file this tool may edit. Naming a stub directly on the command line already
  worked; this makes discovery agree with it.
- **A dynamic-resolution first argument written as a STRING is reported**, for the method
  spelling: `monkeypatch.setattr("yaml.load", stub)` now records `{"kind": "setattr",
  "handle": "yaml", "attribute": null}`, where before it was reported nowhere while
  `monkeypatch.setattr(yaml.loader, "Loader", stub)` beside it was. `_dotted_handle` needs
  the argument to bottom out in a name, so the literal form fell through the gate that
  exists to drop handles the file never imported — and this one names a handle it did.
  The builtin spelling stays unreported (`setattr("yaml.load", stub)` sets an attribute on
  a `str`), the string's tail is not split into `attribute`, and a string whose head no
  import bound is still nothing. No new field: this is coverage, so the tool's version
  moves and `schemaVersion` does not.
- **A string dynamic-resolution target now resolves through an alias, and an unreadable
  one is reported rather than dropped.** Three gaps in the bullet above, all found by
  adversarial review of it. (1) `import yaml as y` binds `y`, but `"yaml.load"` — the
  string pytest actually resolves, since it goes through the import system and not through
  this file's namespace — was matched against bound names only, so the resolvable spelling
  was silence while `"y.load"` was reported: a record withheld on a file that plainly
  imported the distribution. A string is now matched against each site's source module
  path too (`import`/`dynamic` sites, whole dotted prefix), and `handle` is the BOUND name
  either way, because that is the name a consumer joins against `bindings`. (2) A target
  the analysis cannot read — `f"yaml.{name}"`, `"ya" + "ml.load"`, `%`, `.format()` — was
  reported nowhere at all, the opposite of the neighbouring rule for a computed
  `import_module(x)`; it is now reported with `handle: null`, so an empty
  `dynamicResolution` keeps meaning "resolves nothing at runtime". The literal half of an
  f-string is not guessed into a handle, and a first argument that is merely an expression
  (`mp.setattr(obj, "attr", value)`) is still not reported. (3) A target with no dot
  (`"yaml"`) was reported already, though every sentence framed the feature as a dotted
  path and no test pinned it; it stays reported — it names the whole module — and is
  pinned now. Coverage and accuracy again: no field changed name, value or position, every
  record a 1.6.0-to-date build emitted is emitted unchanged, and `schemaVersion` stays at
  `1.1`.


### Documentation
- **`INSTALL.md` and `readme.md` now agree with each other and with `pyproject.toml`.**
  `INSTALL.md` quoted version `1.2.1` throughout, listed two console scripts where
  `[project.scripts]` defines three (`pycheck`, plus the `import-checker` /
  `python-import-checker` aliases), and offered "install from PyPI once published" —
  while `readme.md` told users to `pip install Dependably.pycheck` with no index at all.
  This package is published to the private Dependably registry ONLY, so the unqualified
  line was the wrong one: both now name the private index, and point at `~/.netrc` or
  `pip.conf` for credentials rather than embedding them in a URL.
- **The version literals in the docs are checked, not just corrected.** The release bump
  had left `INSTALL.md` on `1.5.0` — including two `pip install
  dist/dependably_pycheck-1.5.0-*` commands naming artefacts `python -m build` no longer
  produces — and the readme's canonical `--imports` sample printed `"toolVersion":
  "1.5.0"` beside `"schemaVersion": "1.1"`, a pair no build has ever emitted.
  `tests/unit/test_docs_consistency.py` now asserts that every envelope sample in the
  readme carries this build's version and the schema constant its own `documentType`
  selects, and that the INSTALL.md wheel filenames match `pyproject.toml`. `src/__init__.py`
  was a third copy of the version (still `1.2.4`) and re-exports `checker.__version__`
  instead.


### Changed
- **The `--imports` document's `schemaVersion` is now `1.1`, and the two document types
  version independently.** `schemaVersion` describes the DOCUMENT, not the tool: MINOR
  for a purely additive change (read it, note it, proceed), MAJOR when something released
  is removed, renamed, moved or changes meaning (refuse rather than guess), and neither
  for a change in coverage or accuracy — that is what the tool's own semver is for. The
  rule is stated in `readme.md` beside the document spec. The findings document stays at
  `1.0` and is untouched: the two share an envelope identity, not a payload, so a single
  number would have to move whenever either payload grew — telling every findings
  consumer that something had changed when nothing had. `documentType` already says which
  document is in hand, so it is the key the version is read beside. 1.4.0 and 1.5.0 each
  grew this document while the number stayed at `1.0`, which is why the only consumer
  probes for key presence rather than comparing versions.
- **The release pipeline is now tag-driven.** `publish` (upload to the private
  registry) and `publish-github` (mirror to GitHub) were gated on a manual job
  on the default branch, so a published wheel had no immutable ref behind it —
  a consumer could not pin to anything verifiable, and a reader could not tell
  which commit produced it. Both are now gated on an annotated `vX.Y.Z` tag
  instead, verified by a new `validate-release-tag` job: the tag must be
  annotated (not lightweight), its commit must be the one the pipeline is
  running on, that commit must be an ancestor of the default branch, and
  `pyproject.toml`'s version must match the tag — the exact check that would
  have caught 1.5.0/1.6.0 shipping unreleased and out of sync with the last
  pushed tag (moonlitlabs/pycheck#29). Manual approval is unchanged.

## [1.5.0] - 2026-09-12

### Added

Three additions to the `--imports` facts document, each closing a gap that forced its
first consumer (the sbom-reach reachability tool) to re-scan the raw source with regexes
on top of the facts pycheck had just handed it — which is the thing publishing facts was
meant to eliminate. All three are **additive**: every field released in 1.4.0 keeps its
name, its value and its position, the findings envelope is untouched, and no other mode
changes.

- **`dynamicResolution` per file: reaching a module's contents without naming them.**
  `getattr` / `setattr` / `delattr` on a handle the file imported, a `globals()` /
  `locals()` / `vars()` subscript, `exec` / `eval`, and a **computed**
  `importlib.import_module(x)` / `__import__(x)` — the last of which was previously
  reported nowhere at all, since there is no module name to report. Each record carries
  the **handle** it names (`{"kind": "setattr", "handle": "yaml", "attribute": "loader",
  "line": 7}`), because a consumer attributes these per handle: a `getattr(settings, …)`
  must not implicate an unrelated distribution imported by the same file. The handle is
  read off the FIRST ARGUMENT, never the receiver, so the common pytest idiom
  `monkeypatch.setattr(yaml.loader, "Loader", stub)` is caught while `getattr(self, name)`
  and `getattr(settings, name)` are not reported at all. Shapes that name no handle say so
  explicitly with `"handle": null` — "names nothing" is a different fact from "not
  present". The list is per FILE and joined by NAME: a record is not an import site, and
  the handle may well have been bound by a different site of the same file.
- **`bareUse` per site: was the binding ever read WITHOUT being the base of an attribute
  chain** — `register(yaml)` rather than `yaml.load(...)`. That is the "handed to something
  that can reach anything in the module" signal, and it was unrecoverable whenever
  `attributes` was non-empty, because the document recorded the accesses and not the read.
  Always a subset of `referenced`; a call of the binding counts, a string forward reference
  does not.
- **`imported` per site: the source module's own name for what the site binds.**
  `from a.b import c as d` reported `qualified: "a.b"` and `bindings: ["d"]` — the same
  shape as `from a import c as d` — so `c` appeared in no field and the consumer read raw
  source to recover it. `imported` is the name as the statement spells it: the symbol for a
  from-import, the whole dotted path for a plain one (`import a.b.c` → `a.b.c`, where
  `qualified` stops at `a.b`), the literal for a dynamic one.

pycheck still learns nothing about distributions, purls, SBOMs or vulnerabilities: these
are language facts about what the code does. The symbol a `getattr` resolves is
deliberately not reported even when it is a literal — the handle is the fact, and a
consumer narrowing to `"load"` would under-report wherever a computed call sits beside it.

## [1.4.0] - 2026-09-12

### Added

- **`--imports`: a read-only export of Python import facts.** pycheck already computes,
  per file, which imports exist and whether each bound name is referenced — that is how
  `--check` finds unused imports. A second consumer (the sbom-reach reachability tool)
  had reimplemented a weaker, line-wise version of the same analysis, and got `__all__`
  re-exports and string forward-ref annotations wrong: a scanner that masks string
  literals cannot see them. `--imports` publishes the facts instead. Per file, per import
  site: the top-level `module` and the two-segment `qualified` name, `line`, `kind`
  (plain / from-import / dynamic), `relative`, `conditional`, `bindings`, `referenced`,
  `reexported`, and the `attributes` accessed on each binding. pycheck learns nothing
  about distributions, purls or vulnerabilities — mapping an import name to the
  distribution that ships it (`PyYAML` → `yaml`) stays with the consumer, which has the
  installed metadata to do it properly.
- **`attributes` carries the whole dotted chain** accessed on a binding — `yaml.load` →
  `load`, `google.genai.Client` → `genai.Client`, `a.b.c.run` → `b.c.run` (maximal chain
  only, never its prefixes). For a dotted or namespace module the first segment is module
  path rather than symbol, so a truncated chain answers nothing about `google-genai`,
  precisely the kind of distribution whose symbols a consumer asks about; matched against
  `qualified`, the prefix strips off and leaves `Client`. A chain running through a call
  or subscript ends there, so a method invoked on an *instance* of an imported class
  (`BeautifulSoup(html).find_all(...)`) is deliberately absent: attributing it would need
  type inference, which a facts tool must not guess at. Documented, because an empty
  `attributes` is opaque — "no attribute access on the binding was observed", never
  "that symbol is unused".
- **A sibling document type, not a new finding kind.** Import facts have no severity, so
  putting them in the shared envelope's `findings` array would be a lie (and would let
  `--fail-on` gate CI on ordinary imports). The imports document keeps the envelope's
  identity fields (`tool` / `toolVersion` / `schemaVersion` / `target` / `summary`),
  replaces `findings` with `imports`, and adds an explicit `documentType` discriminator
  so a consumer never has to infer the payload from whichever key happens to be present.
  The findings envelope is untouched: a document with no `documentType` is a findings
  document. This is the precedent for nucheck and npm-check growing facts documents of
  their own.
- **`unanalyzable` is part of the contract.** Every path that could not be read or parsed
  is reported there with a `kind` (`file` or `directory`) and a reason, and counted in
  `summary`; a scan that hits one still succeeds and reports the rest. That includes whole
  **directories** the walk could not list or would not follow — discovery walks with
  `os.walk(onerror=...)` rather than `Path.glob`, which silently swallows an unreadable
  directory and never descends a symlinked one, so a symlinked package directory used to
  disappear from the document altogether. Symlinked directories are deliberately not
  followed (a link can leave the tree or cycle) and are reported as a gap; naming one as
  the target scans it normally. `--check` / `--cleanup` discovery is unchanged for every
  tree that does not contain a *directory* whose own name ends in `.py` (see Fixed,
  below). A file that parses but is too deeply nested to walk is reported
  (`analysis error: RecursionError`) rather than coming back as "imports nothing".
  Absence of evidence is only a negative if the search actually ran — a silently skipped
  path would let a consumer report "nothing references this" about code nobody read.
  Reasons carry no machine-specific paths, and the document is deterministic (files and
  `unanalyzable` sorted by path, sites in source order), so it depends on neither
  filesystem iteration order nor the interpreter version.
- **`--modules A,B,C`** — an `--imports` emission filter for large trees. It changes
  which sites are printed, never the facts: every scanned file is still listed, and a
  kept site is identical to its unfiltered form. `summary.imports` is the post-filter
  count, so it always matches the document; `scanned` and `analyzed` are unaffected.
- `--imports` is a report, not a gate: it exits `0` whenever the scan ran, including when
  files were unanalyzable, and `--fail-on` is inert in the mode.

### Fixed

- **A directory whose name ends in `.py` no longer aborts the whole scan.** `Path.glob`
  reported such a directory as a *file*, so `--check` failed the entire run with
  `Path is not a file: .../pkg.py` and exited `2` without emitting any document. The
  `os.walk`-based discovery separates directories from files, so the directory is walked
  (its contents are scanned) and the run completes normally. This is the one user-visible
  difference in `--check` / `--cleanup` discovery: on such a tree the exit code changes
  from `2` to whatever the findings warrant, and a JSON document is now produced where
  none was before.
- **A file named literally `.py` (or `.pyw`) is scanned again.** It has no suffix by
  `pathlib`'s reckoning — the name is all stem — so a `Path(name).suffix` test dropped it
  from every mode with no `unanalyzable` entry, while `glob("*.py")` had matched it. The
  walk now tests `name.endswith(...)`. Microscopic in practice, but a path vanishing
  unremarked is precisely the class `unanalyzable` exists to eliminate.
- **`failOn.severity: "warning"` now actually gates on warning-level findings.** pycheck
  mapped the word `warning` onto two different rungs of the spec §4.2 severity ladder:
  `validators.config` correctly resolved a config's `failOn.severity: "warning"` to
  `moderate`, but `checker._SEVERITY_LADDER` ranked an internal warning finding one rung
  lower, at `low` — so the gate threshold sat above every warning it was meant to catch and
  could never trip. A `warn`-severity rule violation (e.g. `possible-intentional-import`) is
  now ranked `moderate`, matching the config-side alias, so a `failOn: {"severity": "warning"}`
  gate trips on it as documented.
- **An unrecognized key in the `.dependably` `common` section no longer warns.** `common` is
  shared by every tool in the suite, so a key pycheck does not know is normally a sibling
  tool's legitimate key, not a typo — warning on it made a correct config noisy in proportion
  to how many tools an org runs. The warning is now raised only for the `pycheck` section,
  matching how unknown *rule ids* were already handled and what the spec requires (§8).

## [1.3.0] - 2026-07-16

### Changed

- **Unpinned dependencies now gate `--validate` by default (`pinned-versions`, error).**
  `REQ_UNPINNED` was a warning, and a warning never fails a `--validate` run — so unpinned
  ranges in `requirements*.txt` were never actually gated by a default run or a pre-commit
  hook built on it. Unpinned findings are now errors under the new cross-tool
  `pinned-versions` rule (suite parity with npm-check 1.8.0 / nucheck), so a default run
  exits 1. Restore the previous behavior per repo via `.dependably`
  (`"pycheck": { "rules": { "pinned-versions": "warn" } }` or `"off"`), or per run with
  `--rule pinned-versions:warn`.

### Added

- **`pyproject.toml` dependencies are pin-checked too.** Unpinned entries in
  `[project.dependencies]` and every `[project.optional-dependencies]` group are flagged
  `PP_UNPINNED` under the same `pinned-versions` rule. Direct-URL requirements count as
  pinned; `[build-system].requires` stays loose by design.
- **The `.dependably` `rules` map is now applied.** Previously parsed and validated but
  never consumed, per-rule severities (`error` / `warn` / `off`) now remap findings before
  reporting and exit-code resolution: `pinned-versions` covers `REQ_UNPINNED`/`PP_UNPINNED`,
  and the `valid-requirements` / `valid-pyproject` / `valid-pip-conf` families cover their
  code prefixes. `off` drops a finding entirely (unlike an `exceptions` entry, which keeps
  it visible as suppressed). Security findings (plaintext credentials, `--trusted-host`,
  untrusted indexes) remain hard errors and cannot be downgraded.
- **`--rule ID:SEVERITY` CLI flag** (repeatable) overrides the config's `rules` map for one
  run — e.g. `--rule pinned-versions:warn`. Unknown ids and bad severities are usage
  errors (exit 2).
- This `CHANGELOG.md`.

### Fixed

- The repo's own dev dependencies (`requirements-dev.txt`, the pyproject `dev` group) are
  now exact-pinned, so pycheck's pre-commit hook passes its own new gate (dogfooding).
