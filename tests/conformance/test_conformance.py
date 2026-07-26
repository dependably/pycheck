"""Replay the cross-language ``.dependably`` conformance corpus.

The corpus under ``tests/conformance/dependably/cases`` is vendored verbatim from
the dependably-spec repository (see ``tests/conformance/VENDOR.md``) and pins the
behaviour every Dependably tool must implement. A case that fails here is a drift
report against the shared contract, not against this suite.

Two replay lanes, because the spec defines two kinds of case (§12.1):

* **Loader lane** -- cases whose ``tool`` field is ``$any`` are *vocabulary-bound*:
  every tool-specific name in them is a placeholder this adapter binds to pycheck's
  own vocabulary before the case runs (§12.2). They are materialized into a temp
  repository and driven through the REAL entry point,
  ``validators.config.load_config(target, config_path)`` -- deliberately not through
  the primitives it calls. A suite that reached past ``load_config`` into
  ``parse_exceptions``/``_merge_rules`` would still pass with a broken loader, which
  is the failure mode this lane exists to catch.

* **Grammar lane** -- cases whose ``tool`` field names another tool carry that tool's
  literal vocabulary: their config lives under a section pycheck never reads and
  names rules pycheck does not define, so ``load_config`` resolves nothing from them.
  §12.1 says an adapter for a different tool replays such a case's *grammar* only,
  which is what this lane does: the exception entries are parsed as pycheck's own and
  matched against the case's synthetic findings.

Every vendored case belongs to exactly one lane, is skipped for a named unmet
capability (§12.5), or is registered in ``WAIVED``/``KNOWN_DIVERGENCES`` with a
reason. The coverage tests at the bottom enforce that -- silently filtering by
filename prefix is how a corpus grows cases nobody runs.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from checker import gate_trips  # noqa: E402
from validators.config import (  # noqa: E402
    APPLICABLE_SELECTORS,
    DEPRECATED_SECTION_KEY,
    KNOWN_RULES,
    SECTION_KEY,
    SharedConfigError,
    load_config,
    resolve_config_gate,
)
from validators.exceptions import (  # noqa: E402
    ExceptionConfigError,
    is_expired,
    match_exception,
    parse_exceptions,
)

CASES_DIR = Path(__file__).parent / "dependably" / "cases"

# The name this adapter replays as, in the spec §3.3 tool registry.
TOOL_NAME = SECTION_KEY

# --------------------------------------------------------------------------
# Vocabulary binding (spec §12.2)
# --------------------------------------------------------------------------

# Every placeholder the spec defines, bound to pycheck's own vocabulary. Binding is
# exact WHOLE-STRING replacement -- never substring, so `$rule1` can never eat a
# hypothetical `$rule10`.
#
# `$foreignRule` and `$foreignKey` have to name things that are real somewhere in the
# suite and absent here, or the cases using them stop testing anything:
#   * `install-scripts` is npm-check's rule (its `DEFAULT_CONFIG.rules` registry in
#     src/audit-config.js) and is not in pycheck's KNOWN_RULES.
#   * `ignoreUnusedPackages` is nucheck's own-section legacy key (spec §7.1) and is
#     not one of the keys pycheck recognizes.
# `$unknownRule` is deliberately in no tool's registry at all.
BINDINGS: Dict[str, str] = {
    "$tool": SECTION_KEY,
    "$alias": DEPRECATED_SECTION_KEY,
    "$rule1": "unused-import",
    "$rule2": "pinned-versions",
    "$foreignRule": "install-scripts",
    "$unknownRule": "no-such-rule-in-any-registry",
    "$foreignKey": "ignoreUnusedPackages",
}

# `$schema` is a configuration key, not a placeholder (spec §12.3): never bound, and
# never reported as unbound either.
NEVER_BOUND = frozenset({"$schema"})

# A placeholder occupies a whole string. Anything still matching this after binding is
# a placeholder this adapter does not know, and §12.7 requires the run to fail rather
# than hand it to the loader: an unbound `$tool` becomes an unknown top-level section,
# which §3.5 requires be ignored silently -- the case would then pass asserting nothing.
_PLACEHOLDER_RE = re.compile(r"^\$[A-Za-z][A-Za-z0-9_]*$")

# The subtrees binding applies to (spec §12.2).
_BOUND_SUBTREES = ("files", "cli", "findings", "expect")

# --------------------------------------------------------------------------
# Capabilities (spec §12.5)
# --------------------------------------------------------------------------

# Derived from pycheck's own declarations rather than hand-listed, so adding a
# selector to APPLICABLE_SELECTORS or retiring the alias section key moves the
# capability set with it.
CAPABILITIES: Set[str] = {f"{selector}Selector" for selector in APPLICABLE_SELECTORS}
if DEPRECATED_SECTION_KEY:
    CAPABILITIES.add("alias")

# --------------------------------------------------------------------------
# Case ledger
# --------------------------------------------------------------------------

# Cases pycheck replays at the grammar level only (spec §12.1). Each carries another
# tool's literal vocabulary -- a section pycheck never reads, naming rules pycheck does
# not define -- so the real loader resolves nothing from it. The exception grammar they
# exercise is shared, so the entries are parsed and matched directly instead.
GRAMMAR_ONLY: Dict[str, str] = {
    "exceptions-common-and-tool-union": (
        "cslint case: the tool half of the union lives in the `cslint` section, which pycheck "
        "never reads, so only the grammar of the two entries is portable."
    ),
    "exceptions-expired": (
        "npm-check case: the exception lives in the `npm-check` section and names the "
        "`install-scripts` rule, neither of which pycheck resolves."
    ),
    "exceptions-id-advisory": (
        "nucheck case: the exception lives in the `nucheck` section and names the "
        "`vulnerable-package` rule, neither of which pycheck resolves."
    ),
    "exceptions-package-selector": (
        "npm-check case: the exception lives in the `npm-check` section and names the "
        "`install-scripts` rule, neither of which pycheck resolves."
    ),
    "exceptions-package-version-pin": (
        "nucheck case: the exception lives in the `nucheck` section and names the "
        "`vulnerable-package` rule, neither of which pycheck resolves."
    ),
    "exceptions-path-and-symbol-and": (
        "codemetrics case: the exception lives in the `codemetrics` section and ANDs `path` "
        "with `symbol`, selectors pycheck rejects in its own section by design."
    ),
    "exceptions-suppressed-still-counted": (
        "npm-check case: the exception lives in the `npm-check` section and names the "
        "`unused-dependencies` rule, neither of which pycheck resolves."
    ),
    "exceptions-unused-warns": (
        "npm-check case: the exception lives in the `npm-check` section and names the "
        "`install-scripts` rule, neither of which pycheck resolves."
    ),
    "validation-exception-bad-expires": (
        "npm-check case: the malformed entry lives in the `npm-check` section, so the loader "
        "would never parse it; the grammar lane parses it as pycheck's own section instead."
    ),
    "validation-exception-bad-selector-own-section": (
        "npm-check case: `symbol` is rejected only in the OWN section, so the entry has to be "
        "parsed as pycheck's own section rather than read from `npm-check`."
    ),
    "validation-exception-missing-reason": (
        "npm-check case: the malformed entry lives in the `npm-check` section, so the loader "
        "would never parse it; the grammar lane parses it as pycheck's own section instead."
    ),
    "validation-exception-no-selector": (
        "npm-check case: the malformed entry lives in the `npm-check` section, so the loader "
        "would never parse it; the grammar lane parses it as pycheck's own section instead."
    ),
}

# Cases pycheck cannot replay at all. Empty is the goal. A waiver may only cover a case
# authored in another tool's vocabulary -- the coverage tests enforce that, so a case
# authored for pycheck can never be waived.
WAIVED: Dict[str, str] = {}

# Cases pycheck replays but does not satisfy. Each is a BUG, not a waiver: the case is
# replayed and asserted to STILL FAIL, so fixing the bug trips this suite and forces the
# entry to be deleted. The entry cannot outlive the defect.
KNOWN_DIVERGENCES: Dict[str, str] = {
    "exceptions-expired": (
        "pycheck maps the word `warning` onto two different rungs of the §4.2 ladder. "
        '`validators.config._SEVERITY_ALIASES` resolves a file\'s `failOn.severity: "warning"` '
        "to `moderate`, which is what the spec says; `checker._SEVERITY_LADDER` ranks an "
        "internal warning finding as `low`. A gate written the documented way therefore sits "
        "one rung above every warning it was meant to catch and can never trip: this case's "
        "expired exception re-arms its finding, the run should gate, and pycheck exits clean. "
        'Reproduces outside the corpus -- a repo with `failOn: {severity: "warning"}` and one '
        "REQ_UNPINNED warning exits 0, while `--fail-on severity=low` on the same run exits 1. "
        "Fixing it means picking one rung for a warning-class finding across both modules."
    ),
}

# The `expect` axes each lane actually asserts. A case declaring an axis its lane does
# not assert would be under-tested and pass for free, which the coverage tests forbid.
_LOADER_ASSERTED = frozenset({"error", "selectedFile", "warnings", "resolved"})
_GRAMMAR_ASSERTED = frozenset(
    {"error", "warnings", "suppressedFindings", "unusedExceptions", "expiredExceptions", "gated"}
)


def _load_cases() -> List[Dict[str, Any]]:
    return [json.loads(path.read_text(encoding="utf-8")) for path in sorted(CASES_DIR.glob("*.json"))]


CASES: List[Dict[str, Any]] = _load_cases()
BY_NAME: Dict[str, Dict[str, Any]] = {case["name"]: case for case in CASES}


def unmet_capabilities(case: Dict[str, Any]) -> List[str]:
    """Capability tokens a case requires that pycheck does not have (spec §12.5/§12.6)."""
    unmet = [token for token in case.get("requires", []) if token not in CAPABILITIES]
    applies_to = case.get("appliesTo")
    if applies_to is not None and TOOL_NAME not in applies_to:
        unmet.append("appliesTo=" + ",".join(applies_to))
    return unmet


# Which lane a case belongs to. A divergence is still replayed by its own lane -- it is
# just asserted to fail there -- so lane membership is decided before divergences are
# subtracted, and the axis-coverage gate below reads the full lane.
LOADER_LANE = [c for c in CASES if c.get("tool") == "$any" and c["name"] not in WAIVED]
GRAMMAR_LANE = [c for c in CASES if c["name"] in GRAMMAR_ONLY]

# The cases each lane expects to PASS. Capability skips are decided inside the test
# rather than filtered here, so pytest reports every skip by name.
LOADER_CASES = [c for c in LOADER_LANE if c["name"] not in KNOWN_DIVERGENCES]
GRAMMAR_CASES = [c for c in GRAMMAR_LANE if c["name"] not in KNOWN_DIVERGENCES]
DIVERGENT_CASES = [c for c in CASES if c["name"] in KNOWN_DIVERGENCES]

SKIPPED_BY_CAPABILITY: List[Tuple[str, str]] = [
    (c["name"], ", ".join(unmet_capabilities(c))) for c in CASES if unmet_capabilities(c)
]


# --------------------------------------------------------------------------
# Binding
# --------------------------------------------------------------------------


def _bind_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {_bind_value(key): _bind_value(sub) for key, sub in value.items()}
    if isinstance(value, list):
        return [_bind_value(sub) for sub in value]
    if isinstance(value, str):
        return BINDINGS.get(value, value)
    return value


def _unbound_placeholders(value: Any) -> List[str]:
    found: List[str] = []
    if isinstance(value, dict):
        for key, sub in value.items():
            found += _unbound_placeholders(key)
            found += _unbound_placeholders(sub)
    elif isinstance(value, list):
        for sub in value:
            found += _unbound_placeholders(sub)
    elif isinstance(value, str) and value not in NEVER_BOUND and _PLACEHOLDER_RE.match(value):
        found.append(value)
    return found


def bind_case(case: Dict[str, Any]) -> Dict[str, Any]:
    """Bind a vocabulary-bound case to pycheck's vocabulary, and prove nothing is left.

    A tool-specific case carries no placeholders by construction (§12.1) and is passed
    through unbound -- but still checked, so a corpus that violates that rule is caught
    here rather than replayed as an assertion-free no-op (§12.7).
    """
    bound = dict(case)
    if case.get("tool") == "$any":
        for key in _BOUND_SUBTREES:
            if key in case:
                bound[key] = _bind_value(case[key])

    leftover = sorted(set(_unbound_placeholders({key: bound.get(key) for key in _BOUND_SUBTREES})))
    if leftover:
        raise AssertionError(
            "case {!r} carries placeholders this adapter cannot bind: {}. Spec §12.7 forbids "
            "replaying it unbound -- add the binding to BINDINGS rather than letting the case "
            "pass while asserting nothing.".format(case["name"], ", ".join(leftover))
        )
    return bound


# --------------------------------------------------------------------------
# Loader lane
# --------------------------------------------------------------------------


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A temp repository root, marked with ``.git`` so discovery stops at the boundary."""
    root = tmp_path.resolve()
    (root / ".git").mkdir()
    return root


def materialize(root: Path, files: Optional[Dict[str, Any]]) -> None:
    """Write a case's ``files`` verbatim into the repo root."""
    for relative, content in (files or {}).items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        text = content if isinstance(content, str) else json.dumps(content, indent=2)
        target.write_text(text, encoding="utf-8")


def run_loader(root: Path, case: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], Optional[Any]]:
    """Load a case's config the way the CLI does, honouring ``startDir`` and ``cli.config``."""
    start = root
    if case.get("startDir"):
        start = root / case["startDir"]
        start.mkdir(parents=True, exist_ok=True)
    explicit = None
    cli = case.get("cli") or {}
    if cli.get("config"):
        explicit = root / cli["config"]
    try:
        return load_config(target=start, config_path=explicit), None
    except (SharedConfigError, ExceptionConfigError) as error:
        return None, error


def _normalize_rule_entry(entry: Any) -> Tuple[Any, Dict[str, Any]]:
    """Split a rule entry into ``(severity, options)`` (spec §4.1)."""
    if isinstance(entry, list) and entry:
        options = entry[1] if len(entry) > 1 and isinstance(entry[1], dict) else {}
        return entry[0], options
    return entry, {}


def assert_resolved(expected: Dict[str, Any], model: Dict[str, Any]) -> None:
    """Assert the resolved-config axes a case declares, and only those.

    ``rules`` is asserted per declared id rather than as a whole map, matching the
    corpus contract ("subset assertions on the merged config, present keys only") and
    the reference adapter. A case therefore pins the ids it names without forbidding
    others -- notably a sibling tool's id arriving from ``common``.
    """
    if "rules" in expected:
        for rule_id, entry in expected["rules"].items():
            want_severity, want_options = _normalize_rule_entry(entry)
            assert rule_id in model["rules"], "rule {!r} missing from the resolved rules".format(rule_id)
            got_severity, got_options = _normalize_rule_entry(model["rules"][rule_id])
            assert got_severity == want_severity
            for key, value in want_options.items():
                assert got_options.get(key) == value
    if "exclude" in expected:
        assert model["exclude"] == expected["exclude"]
    if "allowedRegistryHosts" in expected:
        assert model["allowed_registry_hosts"] == expected["allowedRegistryHosts"]
    if "failOn" in expected:
        fail_on = model["fail_on"] or {}
        for key, value in expected["failOn"].items():
            assert fail_on.get(key) == value


def replay_via_loader(case: Dict[str, Any], repo: Path) -> None:
    """Drive one case end to end through ``load_config`` and assert what it declares."""
    bound = bind_case(case)
    materialize(repo, bound.get("files"))
    expected = bound.get("expect", {})

    model, error = run_loader(repo, bound)

    if isinstance(expected.get("error"), str):
        assert error is not None, "expected {} but the config loaded cleanly".format(expected["error"])
        assert error.code == expected["error"]
        return
    if error is not None:
        raise error  # an unexpected raise IS the case failing; report it as itself
    assert model is not None

    if "selectedFile" in expected:
        assert model["config_path"] is not None
        selected = Path(model["config_path"]).resolve().relative_to(repo)
        assert selected.as_posix() == expected["selectedFile"]

    if "warnings" in expected:
        assert sorted({warning.code for warning in model["warnings"]}) == sorted(set(expected["warnings"]))

    if "resolved" in expected:
        assert_resolved(expected["resolved"], model)


@pytest.mark.parametrize("case", LOADER_CASES, ids=lambda c: c["name"])
def test_conformance_via_loader(case: Dict[str, Any], repo: Path) -> None:
    unmet = unmet_capabilities(case)
    if unmet:
        pytest.skip("{}: pycheck lacks capability {} (spec §12.5)".format(case["name"], ", ".join(unmet)))
    replay_via_loader(case, repo)


# --------------------------------------------------------------------------
# Grammar lane
# --------------------------------------------------------------------------


def _config_object(case: Dict[str, Any]) -> Any:
    """The config object a case materializes under its selected file."""
    files = case.get("files", {})
    cli = case.get("cli") or {}
    if cli.get("config"):
        return files[cli["config"]]
    for name in (".dependably", ".dependably-check"):
        if name in files:
            return files[name]
    raise AssertionError("case {} has no config file".format(case["name"]))


def _sections(config: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Split a case's config into ``(common, own)``.

    A tool-specific case puts its settings under its own tool's key; the grammar lane
    replays that section as pycheck's own, which is exactly what §12.1's "grammar only"
    allowance is for.
    """
    common = config.get("common") if isinstance(config.get("common"), dict) else {}
    own: Dict[str, Any] = {}
    for key, value in config.items():
        if key in ("common", "version", "$schema") or not isinstance(value, dict):
            continue
        own = value  # fixtures carry exactly one tool section
    return common, own


def _parse_all(config: Dict[str, Any], *, strict_own: bool) -> List[Dict[str, Any]]:
    """Parse a case's ``common`` + tool-section exceptions.

    ``strict_own`` -- when True (validation cases) the tool section is parsed as
    pycheck's OWN section, so an inapplicable selector (``symbol``) raises
    ``EXCEPTION_BAD_SELECTOR``. When False (matching cases) both sections are parsed
    tolerantly: cross-tool fixtures carry ``path``/``symbol`` selectors pycheck's own
    findings never emit, and the matcher still has to handle them correctly.
    """
    common, own = _sections(config)
    parsed = parse_exceptions(common.get("exceptions"), source="common", applicable_selectors=APPLICABLE_SELECTORS)
    parsed += parse_exceptions(
        own.get("exceptions"),
        source="own" if strict_own else "common",
        applicable_selectors=APPLICABLE_SELECTORS,
    )
    return parsed


def _finding_shape(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize a corpus finding for the matcher.

    Corpus findings carry ``package`` as ``name`` or ``name@version``; split on the last
    ``@`` so version-pin matching works. Null fields are dropped so an absent selector
    cannot accidentally match.
    """
    package = raw.get("package")
    name, version = package, None
    if isinstance(package, str):
        at = package.rfind("@")
        if at > 0:
            name, version = package[:at], package[at + 1 :]
    shape: Dict[str, Any] = {"rule": raw.get("rule")}
    if name is not None:
        shape["package"] = name
    if version is not None:
        shape["version"] = version
    for field in ("path", "symbol", "id"):
        if raw.get(field) is not None:
            shape[field] = raw[field]
    return shape


# The §4.2 rule severities mapped onto the internal severities ``gate_trips`` reads.
_RULE_SEVERITY_TO_INTERNAL = {"error": "error", "warn": "warning"}


def _is_gated(config: Dict[str, Any], survivors: Iterable[Dict[str, Any]]) -> bool:
    """Reconstruct the gate decision through pycheck's own gate (spec §4.3).

    A corpus finding is synthetic and cannot flow through a real run, so the inputs are
    rebuilt from the case: each surviving finding takes the severity its rule is
    configured with (defaulting to ``error``, dropping ``off``), and the gate rules come
    from the section's ``failOn`` through the same resolution the CLI uses.
    """
    common, own = _sections(config)
    rules = {**(common.get("rules") or {}), **(own.get("rules") or {})}
    raw_findings: List[Dict[str, Any]] = []
    for finding in survivors:
        entry = rules.get(finding["rule"])
        severity = _normalize_rule_entry(entry)[0] if entry is not None else "error"
        internal = _RULE_SEVERITY_TO_INTERNAL.get(str(severity))
        if internal is not None:
            raw_findings.append({"severity": internal})
    return gate_trips(raw_findings, resolve_config_gate({"fail_on": own.get("failOn")}, None))


def replay_exception_grammar(case: Dict[str, Any]) -> None:
    """Replay one tool-specific case's shared exception grammar (spec §12.1)."""
    bound = bind_case(case)
    config = _config_object(bound)
    expected = bound["expect"]
    today = bound.get("today")

    if isinstance(expected.get("error"), str):
        with pytest.raises(ExceptionConfigError) as raised:
            _parse_all(config, strict_own=True)
        assert raised.value.code == expected["error"]
        return

    exceptions = _parse_all(config, strict_own=False)
    findings = [_finding_shape(finding) for finding in bound.get("findings", [])]
    live = [ex for ex in exceptions if not is_expired(ex, today)]

    suppressed = [i for i, f in enumerate(findings) if any(match_exception(ex, f) for ex in live)]
    matched = {id(ex) for ex in live for f in findings if match_exception(ex, f)}
    unused = [i for i, ex in enumerate(exceptions) if id(ex) not in matched and not is_expired(ex, today)]
    expired = [i for i, ex in enumerate(exceptions) if is_expired(ex, today)]

    if "suppressedFindings" in expected:
        assert suppressed == sorted(expected["suppressedFindings"])
    if "unusedExceptions" in expected:
        assert unused == sorted(expected["unusedExceptions"])
    if "expiredExceptions" in expected:
        assert expired == sorted(expected["expiredExceptions"])
    if "warnings" in expected:
        codes = set()
        if unused:
            codes.add("UNUSED_EXCEPTION")
        if expired:
            codes.add("EXPIRED_EXCEPTION")
        assert sorted(codes) == sorted(set(expected["warnings"]))
    if "gated" in expected:
        survivors = [f for i, f in enumerate(findings) if i not in suppressed]
        assert _is_gated(config, survivors) is expected["gated"]


@pytest.mark.parametrize("case", GRAMMAR_CASES, ids=lambda c: c["name"])
def test_conformance_exception_grammar(case: Dict[str, Any]) -> None:
    unmet = unmet_capabilities(case)
    if unmet:
        pytest.skip("{}: pycheck lacks capability {} (spec §12.5)".format(case["name"], ", ".join(unmet)))
    replay_exception_grammar(case)


# --------------------------------------------------------------------------
# Known divergences
# --------------------------------------------------------------------------


@pytest.mark.parametrize("case", DIVERGENT_CASES, ids=lambda c: c["name"])
def test_known_divergence_still_fails(case: Dict[str, Any], repo: Path) -> None:
    """A registered divergence must keep failing, so the entry cannot outlive the defect.

    Replayed by whichever lane owns it, so a divergence is a real replay whose only
    difference is the direction of the assertion.
    """
    try:
        if case["name"] in GRAMMAR_ONLY:
            replay_exception_grammar(case)
        else:
            replay_via_loader(case, repo)
    except (AssertionError, SharedConfigError, ExceptionConfigError):
        # A wrong assertion outcome or an unexpected typed config error is the divergence.
        # Anything else (TypeError, KeyError) is an adapter bug and must surface as one.
        return
    pytest.fail(
        "{} now conforms -- delete its KNOWN_DIVERGENCES entry so the case is replayed "
        "for real.".format(case["name"])
    )


# --------------------------------------------------------------------------
# Coverage
# --------------------------------------------------------------------------


class TestCoverage:
    """Gates on the ledger itself: what is replayed, what is not, and why."""

    def test_accounts_for_every_vendored_case(self) -> None:
        accounted = (
            {case["name"] for case in LOADER_LANE}
            | {case["name"] for case in GRAMMAR_LANE}
            | set(WAIVED)
            | set(KNOWN_DIVERGENCES)
            | {name for name, _ in SKIPPED_BY_CAPABILITY}
        )
        assert sorted(case["name"] for case in CASES if case["name"] not in accounted) == []

    def test_no_case_authored_for_pycheck_is_waived_or_downgraded(self) -> None:
        """A case written in pycheck's own vocabulary must be replayed through the loader.

        The corpus currently holds no case whose ``tool`` is ``pycheck`` -- every
        tool-specific case belongs to a sibling. This test is what makes that fact safe:
        the moment someone adds one and it lands in a waiver or a grammar-only downgrade,
        this fails. A divergence entry is deliberately still allowed, because that one is a
        recorded bug with a test already written for it rather than a case nobody runs.
        """
        own = [case["name"] for case in CASES if case.get("tool") == TOOL_NAME]
        downgraded = set(WAIVED) | set(GRAMMAR_ONLY)
        assert [name for name in own if name in downgraded] == []

    def test_every_vocabulary_bound_case_reaches_the_real_loader(self) -> None:
        """No ``$any`` case may be waived or downgraded: binding is what makes it replayable."""
        vocabulary_bound = [case["name"] for case in CASES if case.get("tool") == "$any"]
        downgraded = set(WAIVED) | set(GRAMMAR_ONLY)
        assert [name for name in vocabulary_bound if name in downgraded] == []

    def test_every_case_binds_completely(self) -> None:
        """Spec §12.7: an unbindable placeholder fails the run, it never reaches the loader."""
        for case in CASES:
            bind_case(case)

    @pytest.mark.parametrize("name,reason", sorted(GRAMMAR_ONLY.items()))
    def test_grammar_only_entry_names_a_real_case_with_a_reason(self, name: str, reason: str) -> None:
        assert name in BY_NAME
        assert BY_NAME[name].get("tool") != "$any"
        assert len(reason) > 20

    @pytest.mark.parametrize("name,reason", sorted(WAIVED.items()) or [(None, None)])
    def test_waived_entry_names_a_real_case_with_a_reason(self, name: Optional[str], reason: Optional[str]) -> None:
        if name is None:
            pytest.skip("no waived cases")
        assert name in BY_NAME
        assert reason is not None and len(reason) > 20

    @pytest.mark.parametrize("name,reason", sorted(KNOWN_DIVERGENCES.items()) or [(None, None)])
    def test_divergence_entry_names_a_real_case_with_a_reason(self, name: Optional[str], reason: Optional[str]) -> None:
        if name is None:
            pytest.skip("no known divergences")
        assert name in BY_NAME
        assert reason is not None and len(reason) > 20

    def test_capability_skips_are_reported_by_name_and_reason(self) -> None:
        """Spec §12.5: a skip is only legitimate if it is announced.

        pycheck has an alias section key, so the two ``requires: ["alias"]`` cases are
        replayed rather than skipped and this list is empty. A future case requiring a
        capability pycheck lacks lands here with its unmet token named.
        """
        for name, reason in SKIPPED_BY_CAPABILITY:
            assert name in BY_NAME
            assert reason, "{} is skipped without naming the unmet capability".format(name)
        assert [name for name, _ in SKIPPED_BY_CAPABILITY] == []

    def test_each_lane_asserts_every_axis_its_cases_declare(self) -> None:
        """A case declaring an axis its lane ignores is under-tested and passes for free."""
        gaps: List[str] = []
        for lane, asserted in ((LOADER_LANE, _LOADER_ASSERTED), (GRAMMAR_LANE, _GRAMMAR_ASSERTED)):
            for case in lane:
                gaps += ["{}.{}".format(case["name"], key) for key in case.get("expect", {}) if key not in asserted]
        assert sorted(gaps) == []

    def test_bindings_are_grounded_in_the_real_vocabulary(self) -> None:
        """The bindings have to be true, or the cases that use them stop meaning anything."""
        assert BINDINGS["$tool"] == SECTION_KEY
        assert BINDINGS["$alias"] == DEPRECATED_SECTION_KEY
        assert BINDINGS["$rule1"] in KNOWN_RULES
        assert BINDINGS["$rule2"] in KNOWN_RULES
        assert BINDINGS["$rule1"] != BINDINGS["$rule2"]
        assert BINDINGS["$foreignRule"] not in KNOWN_RULES
        assert BINDINGS["$unknownRule"] not in KNOWN_RULES
        assert BINDINGS["$foreignKey"] not in ("rules", "exceptions", "exclude", "failOn")
