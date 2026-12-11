#!/usr/bin/env python3
"""
Python Import Checker CLI Tool

A command-line tool to analyze and clean up unused imports in Python files.
Supports both read-only analysis and automatic cleanup of unused imports.
"""

import argparse
import ast
import io
import json
import os
import shutil
import sys
import tokenize
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Set, Tuple

__version__ = "1.6.1"

# Process exit codes, aligned with the Dependably suite convention:
#   0 clean · 1 findings (block) · 2 usage error / operational-internal error.
EXIT_OK = 0
EXIT_FINDINGS = 1
EXIT_ERROR = 2


class ImportCheckerError(Exception):
    """Custom exception for import checker errors."""

    pass


# Identity reported in the shared Dependably finding JSON envelope (schema v1).
TOOL_NAME = "Dependably.pycheck"

# ``schemaVersion`` of the FINDINGS document, and of that document only. It has
# not moved since it shipped, because the findings payload has not changed.
#
# The sibling facts document (``--imports``) versions INDEPENDENTLY, in
# ``import_facts.FACTS_SCHEMA_VERSION``. They share an envelope IDENTITY, not a
# payload: one number covering both would have to move whenever either payload
# grew, telling every findings consumer that something changed when nothing did
# -- and a consumer still could not tell what the new number meant without
# reading ``documentType`` first, which is the field that already partitions
# them. MAJOR.MINOR, with the rule stated in readme.md beside the document spec:
# MINOR for a purely additive change, MAJOR for anything a consumer written
# against the older number could misread.
SCHEMA_VERSION = "1.0"

# pycheck's internal severities map onto the single shared ladder
# (critical > high > moderate > low > info). error->high, warning->moderate,
# matching spec §4.2's alias table (also honoured by
# validators.config._SEVERITY_ALIASES when parsing failOn.severity).
_SEVERITY_LADDER: Dict[str, str] = {"error": "high", "warning": "moderate"}

# Numeric rank for the shared severity ladder (higher == more severe). Used by
# the unified ``--fail-on`` gate to compare a finding's severity to a threshold.
_SEVERITY_RANK: Dict[str, int] = {"info": 0, "low": 1, "moderate": 2, "high": 3, "critical": 4}


def parse_fail_on(rules: List[str]) -> List[Tuple[str, str]]:
    """Validate the suite-canonical ``--fail-on KEY=VALUE`` rules.

    Two keys are accepted across the Dependably suite:
      * ``severity=<critical|high|moderate|low|info>`` -- trip if any finding is
        at or above that level on the shared ladder.
      * ``count=<N>`` -- trip if the total number of findings exceeds ``N``.

    Returns the parsed ``(key, value)`` pairs. Raises ``ValueError`` (with a
    usage-style message) on any malformed rule so the caller can surface it as
    an argparse error (exit 2).
    """
    parsed: List[Tuple[str, str]] = []
    for rule in rules:
        if "=" not in rule:
            raise ValueError(f"invalid --fail-on value '{rule}': expected KEY=VALUE")
        key, _, value = rule.partition("=")
        key = key.strip().lower()
        value = value.strip().lower()
        _validate_fail_on_rule(key, value)
        parsed.append((key, value))
    return parsed


def _validate_fail_on_rule(key: str, value: str) -> None:
    """Validate a single parsed ``--fail-on`` ``key``/``value`` pair.

    Raises ``ValueError`` (with a usage-style message) when the key is unknown or
    the value is invalid for its key. See :func:`parse_fail_on` for the rules.
    """
    if key == "severity":
        if value not in _SEVERITY_RANK:
            raise ValueError(
                f"invalid --fail-on severity '{value}': " "choose from critical, high, moderate, low, info"
            )
    elif key == "count":
        try:
            n = int(value)
        except ValueError:
            n = -1
        if n < 0:
            raise ValueError(f"invalid --fail-on count '{value}': expected a non-negative integer")
    else:
        raise ValueError(f"invalid --fail-on key '{key}': expected 'severity' or 'count'")


def parse_rule_overrides(specs: List[str]) -> Dict[str, str]:
    """Validate the repeatable ``--rule ID:SEVERITY`` overrides.

    Overrides a rule's configured severity for this run (CLI beats the
    ``.dependably`` ``rules`` map, spec §4.1). Returns ``{rule_id: severity}``.
    Raises ``ValueError`` (with a usage-style message) on a malformed spec, an
    unknown rule id, or a severity outside error/warn/off so the caller can
    surface it as an argparse error (exit 2).
    """
    # Lazy import: validators.config imports from checker, so a module-level
    # import here would be circular (same shim pattern as _run_validate).
    try:
        from validators.config import KNOWN_RULES, SEVERITIES
    except ImportError:  # pragma: no cover - import shim
        from .validators.config import KNOWN_RULES, SEVERITIES

    overrides: Dict[str, str] = {}
    for spec in specs:
        if ":" not in spec:
            raise ValueError(f"invalid --rule value '{spec}': expected ID:SEVERITY")
        rule_id, _, severity = spec.partition(":")
        rule_id = rule_id.strip()
        severity = severity.strip().lower()
        if rule_id not in KNOWN_RULES:
            raise ValueError(f"invalid --rule id '{rule_id}': known rules: {', '.join(KNOWN_RULES)}")
        if severity not in SEVERITIES:
            raise ValueError(f"invalid --rule severity '{severity}': choose from {', '.join(SEVERITIES)}")
        overrides[rule_id] = severity
    return overrides


def parse_modules(spec: Optional[str]) -> Optional[Set[str]]:
    """Validate the ``--imports --modules A,B,C`` emission filter.

    Returns the set of top-level module names, or ``None`` when the flag was not
    given (emit every module). Raises ``ValueError`` (usage-style message) when
    the value holds no names, so an empty filter can never be mistaken for
    "no imports found".
    """
    if spec is None:
        return None
    names = {part.strip() for part in spec.split(",") if part.strip()}
    if not names:
        raise ValueError("invalid --modules value: expected a comma-separated list of module names")
    return names


def gate_trips(raw_findings: List[Dict[str, Any]], rules: List[Tuple[str, str]]) -> bool:
    """Return True if any ``--fail-on`` rule trips against the raw findings.

    ``raw_findings`` carry the internal ``severity`` (``error``|``warning``);
    they are mapped onto the shared ladder before comparison so the gate speaks
    the same vocabulary as every other Dependably tool.
    """
    if not rules:
        return False
    ranks = [_SEVERITY_RANK[_SEVERITY_LADDER.get(str(f.get("severity")), "info")] for f in raw_findings]
    for key, value in rules:
        if key == "severity":
            if any(rank >= _SEVERITY_RANK[value] for rank in ranks):
                return True
        elif key == "count" and len(raw_findings) > int(value):
            return True
    return False


# Short, optional remediation hints keyed by ruleId. Anything absent -> null.
_REMEDIATION: Dict[str, str] = {
    "unused-import": "Remove the unused import.",
    "possible-intentional-import": (
        "Verify this import is intentional (side-effect / re-export) before removing it; "
        "--cleanup leaves it in place unless --remove-possible-reexports is also passed."
    ),
}


def _to_finding(raw: Dict[str, Any], category: str) -> Dict[str, Any]:
    """Map an internal finding dict to the shared schema-v1 ``Finding`` shape.

    Internal findings carry ``code`` / ``file`` / ``line`` / ``message`` /
    ``severity`` (``error``|``warning``); the shared shape uses ``ruleId``,
    ``category``, a ``location`` object, a ladder ``severity`` string and an
    optional ``remediation``.
    """
    rule_id = raw.get("code")
    return {
        "severity": _SEVERITY_LADDER.get(str(raw.get("severity")), "info"),
        "ruleId": rule_id,
        "category": category,
        "message": raw.get("message", ""),
        "location": {
            "file": raw.get("file"),
            "line": raw.get("line"),
            "column": None,
        },
        "remediation": _REMEDIATION.get(str(rule_id)),
    }


def build_json_report(
    target: Any,
    scanned: int,
    raw_findings: List[Dict[str, Any]],
    category: str,
    exit_code: int,
) -> Dict[str, Any]:
    """Assemble the shared Dependably finding JSON envelope (schema v1).

    Every Dependably tool emits this exact envelope so a single consumer parses
    all of them the same way: ``tool`` / ``toolVersion`` / ``schemaVersion`` /
    ``target`` / ``summary`` / ``findings``. ``raw_findings`` (internal shape)
    are mapped to the shared ``Finding`` shape under ``category`` (``lint`` for
    import findings, ``config`` for config-validation findings).

    ``summary.scanned`` is the number of files/artifacts examined,
    ``summary.findings`` always equals ``len(findings)`` (never truncated), and
    ``summary.exitCode`` equals the real process exit code.
    """
    findings = [_to_finding(raw, category) for raw in raw_findings]
    by_severity = {"critical": 0, "high": 0, "moderate": 0, "low": 0, "info": 0}
    for finding in findings:
        by_severity[finding["severity"]] += 1
    return {
        "tool": TOOL_NAME,
        "toolVersion": __version__,
        "schemaVersion": SCHEMA_VERSION,
        "target": str(target),
        "summary": {
            "scanned": scanned,
            "findings": len(findings),
            "bySeverity": by_severity,
            "exitCode": exit_code,
        },
        "findings": findings,
    }


def emit_json(report: Dict[str, Any]) -> None:
    """Write a single JSON document to stdout (kept clean: no text mixed in)."""
    json.dump(report, sys.stdout, indent=2, sort_keys=False)
    sys.stdout.write("\n")


class ImportInfo:
    """Class to store information about an import statement."""

    def __init__(
        self,
        module: str,
        names: List[str],
        alias: Optional[str] = None,
        line_number: int = 0,
        is_from_import: bool = False,
        name_line: Optional[int] = None,
    ):
        self.module = module  # The module being imported
        self.names = names  # List of names being imported (empty for 'import module')
        self.alias = alias  # Alias if used (as clause)
        # The *statement's* opening line (e.g. the `from`/`import` keyword's
        # line). Cleanup keys off this to locate and rewrite the statement, so
        # it deliberately stays the same for every name sharing one statement
        # -- see ``name_line`` below for the line to report to a human.
        self.line_number = line_number
        # The individual name/alias's own line. For a single-line statement
        # this equals ``line_number``; for a multi-line `from x import (...)`
        # it is the physical line that name actually appears on, so reports
        # (and JSON ``location.line``) point at the right place instead of
        # every name being blamed on the opening line. Defaults to
        # ``line_number`` so directly-constructed ``ImportInfo`` objects
        # (as used throughout the test suite) keep their existing behaviour.
        self.name_line = name_line if name_line is not None else line_number
        self.is_from_import = is_from_import  # True for 'from X import Y'
        self.used = False  # Track if this import is used
        # Every name/alias sharing this physical line (for partial rewrites).
        self.all_names_on_line: List[str] = []
        self.all_aliases_on_line: List[Optional[str]] = []
        # True when another statement shares this line (e.g. `import os; f()`);
        # such imports are never auto-removed to avoid deleting the neighbour.
        self.shares_line = False
        # True when this import is the only statement in its (non-module) block;
        # removing it would leave an empty block that no longer parses.
        self.sole_in_block = False
        # Set by ImportChecker._classify_intentional_imports: True when this
        # unused import matches a likely-intentional shape (side-effect
        # import / re-export) so it is reported separately and never
        # auto-removed in --cleanup without the --remove-possible-reexports
        # opt-in. See moonlitlabs/pycheck#26.
        self.possibly_intentional = False
        self.intentional_reason: Optional[str] = None

    @property
    def safe_to_remove(self) -> bool:
        """False when auto-removal would corrupt surrounding code."""
        return not self.shares_line and not self.sole_in_block

    def __repr__(self) -> str:
        return f"ImportInfo(module='{self.module}', names={self.names}, alias='{self.alias}', line={self.line_number})"


def _collect_cast_aliases(tree: ast.AST) -> Set[str]:
    """Local names that refer to ``typing.cast`` (including aliased imports).

    Always seeds with ``{"cast"}`` so the conservative default (a bare ``cast``
    Name, e.g. a shadow or re-export) keeps being treated as a cast call. Then,
    for every ``from typing``/``from typing_extensions import cast [as x]``, adds
    the bound local name so ``from typing import cast as c; c("Decimal", x)`` is
    recognised too. Assignment-aliases (``c = cast``) are out of static reach and
    intentionally not tracked.
    """
    names: Set[str] = {"cast"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in {"typing", "typing_extensions"}:
            for alias in node.names:
                if alias.name == "cast":
                    names.add(alias.asname or alias.name)
    return names


def _cast_type_arg(node: ast.Call, cast_names: Set[str]) -> Optional[ast.expr]:
    """The type argument of a ``cast(...)`` call (positional or ``typ=``), else None.

    Matches ``cast(...)`` (any local name in ``cast_names``, which covers aliased
    ``from typing import cast as c``) and ``x.cast(...)``; the type may be a
    string forward reference whose imports must not be removed as unused.
    """
    func = node.func
    is_cast = (isinstance(func, ast.Name) and func.id in cast_names) or (
        isinstance(func, ast.Attribute) and func.attr == "cast"
    )
    if not is_cast:
        return None
    if node.args:
        return node.args[0]
    return next((kw.value for kw in node.keywords if kw.arg == "typ"), None)


class _NameReferenceVisitor(ast.NodeVisitor):
    """Collect names referenced (loaded) in a module, plus `__all__` exports.

    Names listed in `__all__` are re-exported public API, so an import of such a
    name counts as "used" even when it is not otherwise referenced.
    """

    def __init__(self, references: Set[str], cast_names: Set[str]) -> None:
        self._references = references
        self._cast_names = cast_names

    def visit_Name(self, node: ast.Name) -> None:
        # Only count names that are being loaded (not stored).
        if isinstance(node.ctx, ast.Load):
            self._references.add(node.id)
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        # Handle attribute access like 'module.function'.
        if isinstance(node.value, ast.Name) and isinstance(node.value.ctx, ast.Load):
            self._references.add(node.value.id)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        # `x: "Decimal"` — the annotation may be a string forward reference.
        self._collect_string_annotations(node.annotation)
        # `__all__: list = [...]` — an annotated assignment re-exports too.
        if isinstance(node.target, ast.Name) and node.target.id == "__all__" and node.value is not None:
            self._collect_all_exports(node.value)
        self.generic_visit(node)

    def visit_arg(self, node: ast.arg) -> None:
        # `def f(x: "Decimal")` — argument annotations may be forward references.
        if node.annotation is not None:
            self._collect_string_annotations(node.annotation)
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        # `def f(...) -> "Decimal"` — return annotations may be forward references.
        if node.returns is not None:
            self._collect_string_annotations(node.returns)
        self.generic_visit(node)

    # Async defs carry the same annotation surface.
    visit_AsyncFunctionDef = visit_FunctionDef  # type: ignore[assignment]

    def visit_Call(self, node: ast.Call) -> None:
        # `cast("Decimal", x)` / `typing.cast(...)` — the type arg is a forward
        # reference, whether passed positionally or as ``typ=``.
        type_arg = _cast_type_arg(node, self._cast_names)
        if type_arg is not None:
            self._collect_string_annotations(type_arg)
        self.generic_visit(node)

    def _collect_string_annotations(self, annotation: ast.expr) -> None:
        """Register names used inside string (forward-reference) annotations.

        A forward reference such as ``x: "Decimal"`` or ``Optional["Decimal"]``
        stores the referenced name as a string constant, so it is never seen as
        a normal load. Without this, imports used only in string annotations
        (commonly ``TYPE_CHECKING`` imports) are reported unused — and cleanup
        would delete them, sometimes leaving an empty ``if TYPE_CHECKING:`` block
        that no longer parses.
        """
        for sub in ast.walk(annotation):
            if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                self._collect_forward_ref(sub.value)

    def _collect_forward_ref(self, text: str) -> None:
        try:
            expr = ast.parse(text.strip(), mode="eval")
        except (SyntaxError, ValueError):
            return
        for sub in ast.walk(expr):
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
                self._references.add(sub.id)
            elif isinstance(sub, ast.Attribute) and isinstance(sub.value, ast.Name):
                self._references.add(sub.value.id)

    def visit_Import(self, node: ast.Import) -> None:
        # Skip import statements themselves.
        pass

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        # Skip import statements themselves.
        pass

    def visit_Assign(self, node: ast.Assign) -> None:
        if any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets):
            self._collect_all_exports(node.value)
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        # Handle `__all__ += [...]`.
        if isinstance(node.target, ast.Name) and node.target.id == "__all__":
            self._collect_all_exports(node.value)
        self.generic_visit(node)

    def _collect_all_exports(self, value: ast.expr) -> None:
        if isinstance(value, (ast.List, ast.Tuple)):
            for elt in value.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    self._references.add(elt.value)


class _Scope:
    """One lexical scope in the scope tree built by :func:`scoped_import_usage`."""

    __slots__ = ("kind", "parent", "bound", "globals", "nonlocals", "loads", "import_lines")

    def __init__(self, kind: str, parent: Optional["_Scope"]) -> None:
        self.kind = kind  # "module" | "function" | "class" | "comprehension"
        self.parent = parent
        self.bound: Set[str] = set()  # names bound in this scope
        self.globals: Set[str] = set()
        self.nonlocals: Set[str] = set()
        self.loads: List[str] = []  # names loaded (read) in this scope
        # name -> line numbers of import statements binding it in this scope
        self.import_lines: Dict[str, Set[int]] = {}


def _binds_locally(scope: _Scope, name: str) -> bool:
    """Whether ``name`` is bound in ``scope`` for the purpose of resolving a load.

    In a CLASS body only an import counts as a local binding: a class body runs
    top-to-bottom and reads the enclosing name until a shadowing statement runs,
    and we do not track statement order, so a non-import class-body binding must
    NOT shadow an outer import (that would wrongly mark a used import unused).
    """
    if scope.kind == "class":
        return name in scope.import_lines
    return name in scope.bound


def _resolve_scope(scope: _Scope, name: str) -> Optional[_Scope]:
    """Resolve a load of ``name`` in ``scope`` to the scope that binds it (LEGB).

    Applies Python's rules: ``global`` jumps to module scope, ``nonlocal`` to the
    nearest enclosing function binding, and ordinary lookup skips class scopes
    for anything other than the scope the load occurs in.
    """
    if name in scope.globals:
        module = scope
        while module.parent is not None:
            module = module.parent
        return module if name in module.bound else None
    if name in scope.nonlocals:
        return _nearest_function_binding(scope.parent, name)
    if _binds_locally(scope, name):
        return scope
    outer = scope.parent
    while outer is not None:
        if outer.kind != "class" and name in outer.bound:
            return outer
        outer = outer.parent
    return None


def _nearest_function_binding(start: Optional[_Scope], name: str) -> Optional[_Scope]:
    """Nearest enclosing function scope that binds ``name`` (for ``nonlocal``)."""
    scope = start
    while scope is not None:
        if scope.kind == "function" and name in scope.bound:
            return scope
        scope = scope.parent
    return None


class _ScopeModelBuilder:
    """Walk an AST building the scope tree used to resolve import usage.

    Deliberately conservative: constructs evaluated in the *enclosing* scope
    (decorators, default argument values, annotations, class bases, the outermost
    comprehension iterable) are attributed there, not to the nested scope, so a
    name shadowed inside the nested scope is never mistaken for the import's use
    (and vice-versa). Anything not explicitly modelled is treated as a plain load
    in the current scope, which can only keep an import *used*.
    """

    def __init__(self) -> None:
        self.module = _Scope("module", None)
        self.scopes: List[_Scope] = [self.module]
        # Names that must always count as used: __all__ exports, string
        # forward references, and any global/nonlocal-declared name.
        self.protected: Set[str] = set()
        # Local names that mean ``typing.cast`` (see _collect_cast_aliases).
        self.cast_names: Set[str] = {"cast"}
        # AST node type -> handler. Anything unmapped falls through to a generic
        # child walk (see _walk); async variants share their sync handler.
        self._dispatch: Dict[type, Callable[..., None]] = {
            ast.Name: self._walk_name,
            ast.Attribute: self._walk_attribute,
            ast.Call: self._walk_call,
            ast.Import: self._walk_import,
            ast.ImportFrom: self._walk_import_from,
            ast.Assign: self._walk_assign,
            ast.AugAssign: self._walk_aug_assign,
            ast.AnnAssign: self._walk_ann_assign,
            ast.ListComp: self._walk_list_comp,
            ast.SetComp: self._walk_set_comp,
            ast.GeneratorExp: self._walk_generator_exp,
            ast.DictComp: self._walk_dict_comp,
            ast.For: self._walk_for,
            ast.AsyncFor: self._walk_for,
            ast.With: self._walk_with,
            ast.AsyncWith: self._walk_with,
            ast.ExceptHandler: self._walk_except_handler,
            ast.Global: self._walk_global,
            ast.Nonlocal: self._walk_nonlocal,
            ast.NamedExpr: self._walk_named_expr,
            ast.FunctionDef: self._walk_function,
            ast.AsyncFunctionDef: self._walk_function,
            ast.Lambda: self._walk_lambda,
            ast.ClassDef: self._walk_class_def,
        }

    def build(self, tree: ast.AST) -> None:
        # Compute cast aliases up front: an aliased ``cast`` import can appear
        # after its call site in AST order, so this must precede the walk rather
        # than accumulate during it.
        self.cast_names = _collect_cast_aliases(tree)
        for stmt in getattr(tree, "body", []):
            self._walk(stmt, self.module)

    def _new_scope(self, kind: str, parent: _Scope) -> _Scope:
        scope = _Scope(kind, parent)
        self.scopes.append(scope)
        return scope

    def _bind(self, scope: _Scope, name: str) -> None:
        scope.bound.add(name)

    def _bind_target(self, node: ast.AST, scope: _Scope) -> None:
        """Record assignment targets as bindings (loading any attribute bases)."""
        if isinstance(node, ast.Name):
            self._bind(scope, node.id)
        elif isinstance(node, (ast.Tuple, ast.List)):
            for elt in node.elts:
                self._bind_target(elt, scope)
        elif isinstance(node, ast.Starred):
            self._bind_target(node.value, scope)
        elif isinstance(node, (ast.Attribute, ast.Subscript)):
            self._walk(node, scope)  # `a.b = x` / `a[b] = x` reads `a`

    def _annotation(self, node: Optional[ast.expr], scope: _Scope) -> None:
        """Process an annotation: real names load in ``scope``; string forward
        references contribute protected names."""
        if node is None:
            return
        self._walk(node, scope)
        for sub in ast.walk(node):
            if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                self.protected.update(_forward_ref_names(sub.value))

    def _walk(self, node: ast.AST, scope: _Scope) -> None:
        handler = self._dispatch.get(type(node))
        if handler is not None:
            handler(node, scope)
        else:
            for child in ast.iter_child_nodes(node):
                self._walk(child, scope)

    # --- leaf references -----------------------------------------------------

    def _walk_name(self, node: ast.Name, scope: _Scope) -> None:
        if isinstance(node.ctx, ast.Load):
            scope.loads.append(node.id)
        elif isinstance(node.ctx, (ast.Store, ast.Del)):
            self._bind(scope, node.id)

    def _walk_attribute(self, node: ast.Attribute, scope: _Scope) -> None:
        self._walk(node.value, scope)

    def _walk_call(self, node: ast.Call, scope: _Scope) -> None:
        # `cast("Decimal", x)` / `typing.cast(...)` — the type argument is a
        # string forward reference; protect the names it uses (mirrors the flat
        # pass, so the scoped refinement cannot un-protect what it kept).
        type_arg = _cast_type_arg(node, self.cast_names)
        if isinstance(type_arg, ast.Constant) and isinstance(type_arg.value, str):
            self.protected.update(_forward_ref_names(type_arg.value))
        for child in ast.iter_child_nodes(node):
            self._walk(child, scope)

    # --- imports -------------------------------------------------------------

    def _walk_import(self, node: ast.Import, scope: _Scope) -> None:
        for alias in node.names:
            name = alias.asname or alias.name.split(".")[0]
            self._bind(scope, name)
            scope.import_lines.setdefault(name, set()).add(node.lineno)

    def _walk_import_from(self, node: ast.ImportFrom, scope: _Scope) -> None:
        if node.module == "__future__":
            return
        for alias in node.names:
            if alias.name == "*":
                continue
            name = alias.asname or alias.name
            self._bind(scope, name)
            scope.import_lines.setdefault(name, set()).add(node.lineno)

    # --- assignments / augmented / annotated ---------------------------------

    def _walk_assign(self, node: ast.Assign, scope: _Scope) -> None:
        self._walk(node.value, scope)
        for target in node.targets:
            self._bind_target(target, scope)
        self._maybe_all_exports(node.targets, node.value)

    def _walk_aug_assign(self, node: ast.AugAssign, scope: _Scope) -> None:
        if isinstance(node.target, ast.Name):
            scope.loads.append(node.target.id)  # augmented assignment reads first
            self._bind(scope, node.target.id)
        else:
            self._walk(node.target, scope)
        self._walk(node.value, scope)
        self._maybe_all_exports([node.target], node.value)

    def _walk_ann_assign(self, node: ast.AnnAssign, scope: _Scope) -> None:
        self._annotation(node.annotation, scope)
        if node.value is not None:
            self._walk(node.value, scope)
        self._bind_target(node.target, scope)
        if node.value is not None:
            self._maybe_all_exports([node.target], node.value)

    def _maybe_all_exports(self, targets: List[ast.expr], value: ast.expr) -> None:
        if any(isinstance(t, ast.Name) and t.id == "__all__" for t in targets):
            if isinstance(value, (ast.List, ast.Tuple)):
                for elt in value.elts:
                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                        self.protected.add(elt.value)

    # --- comprehensions / loops / with / try ---------------------------------

    def _walk_comprehension_expr(self, node: ast.AST, scope: _Scope, elements: List[ast.expr]) -> None:
        generators = getattr(node, "generators", [])
        comp = self._new_scope("comprehension", scope)
        for i, gen in enumerate(generators):
            # The outermost iterable is evaluated in the enclosing scope.
            self._walk(gen.iter, scope if i == 0 else comp)
            self._bind_target(gen.target, comp)
            for cond in gen.ifs:
                self._walk(cond, comp)
        for element in elements:
            self._walk(element, comp)

    def _walk_list_comp(self, node: ast.ListComp, scope: _Scope) -> None:
        self._walk_comprehension_expr(node, scope, [node.elt])

    def _walk_set_comp(self, node: ast.SetComp, scope: _Scope) -> None:
        self._walk_comprehension_expr(node, scope, [node.elt])

    def _walk_generator_exp(self, node: ast.GeneratorExp, scope: _Scope) -> None:
        self._walk_comprehension_expr(node, scope, [node.elt])

    def _walk_dict_comp(self, node: ast.DictComp, scope: _Scope) -> None:
        self._walk_comprehension_expr(node, scope, [node.key, node.value])

    def _walk_for(self, node: ast.AST, scope: _Scope) -> None:
        self._walk(node.iter, scope)  # type: ignore[attr-defined]
        self._bind_target(node.target, scope)  # type: ignore[attr-defined]
        for child in node.body + node.orelse:  # type: ignore[attr-defined]
            self._walk(child, scope)

    def _walk_with(self, node: ast.AST, scope: _Scope) -> None:
        for item in node.items:  # type: ignore[attr-defined]
            self._walk(item.context_expr, scope)
            if item.optional_vars is not None:
                self._bind_target(item.optional_vars, scope)
        for child in node.body:  # type: ignore[attr-defined]
            self._walk(child, scope)

    def _walk_except_handler(self, node: ast.ExceptHandler, scope: _Scope) -> None:
        if node.type is not None:
            self._walk(node.type, scope)
        if node.name:
            self._bind(scope, node.name)
        for child in node.body:
            self._walk(child, scope)

    def _walk_global(self, node: ast.Global, scope: _Scope) -> None:
        scope.globals.update(node.names)
        self.protected.update(node.names)

    def _walk_nonlocal(self, node: ast.Nonlocal, scope: _Scope) -> None:
        scope.nonlocals.update(node.names)
        self.protected.update(node.names)

    def _walk_named_expr(self, node: ast.AST, scope: _Scope) -> None:
        self._walk(node.value, scope)  # type: ignore[attr-defined]
        # PEP 572: a walrus inside a comprehension binds in the nearest enclosing
        # non-comprehension scope, not the comprehension itself.
        target_scope = scope
        while target_scope.kind == "comprehension" and target_scope.parent is not None:
            target_scope = target_scope.parent
        self._bind_target(node.target, target_scope)  # type: ignore[attr-defined]

    # --- functions / classes (new scopes) ------------------------------------

    def _walk_function(self, node: ast.AST, scope: _Scope) -> None:
        args = node.args  # type: ignore[attr-defined]
        for decorator in node.decorator_list:  # type: ignore[attr-defined]
            self._walk(decorator, scope)
        for default in list(args.defaults) + [d for d in args.kw_defaults if d is not None]:
            self._walk(default, scope)
        all_args = list(args.posonlyargs) + list(args.args) + list(args.kwonlyargs)
        if args.vararg:
            all_args.append(args.vararg)
        if args.kwarg:
            all_args.append(args.kwarg)
        for arg in all_args:
            self._annotation(arg.annotation, scope)
        self._annotation(getattr(node, "returns", None), scope)
        # PEP 695 type parameters (`def f[T: Bound]`) — their bounds/defaults
        # reference names in the enclosing scope.
        for type_param in getattr(node, "type_params", []):
            self._walk(type_param, scope)
        self._bind(scope, node.name)  # type: ignore[attr-defined]

        fscope = self._new_scope("function", scope)
        for arg in all_args:
            self._bind(fscope, arg.arg)
        for child in node.body:  # type: ignore[attr-defined]
            self._walk(child, fscope)

    def _walk_lambda(self, node: ast.Lambda, scope: _Scope) -> None:
        args = node.args
        for default in list(args.defaults) + [d for d in args.kw_defaults if d is not None]:
            self._walk(default, scope)
        lscope = self._new_scope("function", scope)
        all_args = list(args.posonlyargs) + list(args.args) + list(args.kwonlyargs)
        if args.vararg:
            all_args.append(args.vararg)
        if args.kwarg:
            all_args.append(args.kwarg)
        for arg in all_args:
            self._bind(lscope, arg.arg)
        self._walk(node.body, lscope)

    def _walk_class_def(self, node: ast.ClassDef, scope: _Scope) -> None:
        for decorator in node.decorator_list:
            self._walk(decorator, scope)
        for base in node.bases:
            self._walk(base, scope)
        for keyword in node.keywords:
            self._walk(keyword.value, scope)
        for type_param in getattr(node, "type_params", []):
            self._walk(type_param, scope)
        self._bind(scope, node.name)

        cscope = self._new_scope("class", scope)
        for child in node.body:
            self._walk(child, cscope)


def _forward_ref_names(text: str) -> Set[str]:
    """Names referenced by a string forward-reference annotation (best effort)."""
    names: Set[str] = set()
    try:
        expr = ast.parse(text.strip(), mode="eval")
    except (SyntaxError, ValueError):
        return names
    for sub in ast.walk(expr):
        if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
            names.add(sub.id)
        elif isinstance(sub, ast.Attribute) and isinstance(sub.value, ast.Name):
            names.add(sub.value.id)
    return names


def scoped_import_usage(tree: ast.AST) -> Tuple[Set[Tuple[int, str]], Set[str]]:
    """Return ``(used_keys, protected)`` for scope-aware import-usage refinement.

    ``used_keys`` holds ``(lineno, bound_name)`` for every import binding that at
    least one load resolves to under Python's scoping rules. ``protected`` holds
    names that must always count as used (``__all__`` exports, string forward
    references, ``global``/``nonlocal`` names). The caller keeps its flat "used"
    set as the safety floor and only downgrades an import to unused when it is
    absent from both — so an incomplete model can never fabricate a use it should
    have kept... it can only fail to *downgrade*, never wrongly downgrade.
    """
    builder = _ScopeModelBuilder()
    builder.build(tree)
    used_keys: Set[Tuple[int, str]] = set()
    for scope in builder.scopes:
        for name in scope.loads:
            resolved = _resolve_scope(scope, name)
            if resolved is not None and name in resolved.import_lines:
                for lineno in resolved.import_lines[name]:
                    used_keys.add((lineno, name))
    return used_keys, builder.protected


class ImportChecker:
    """Main class for handling Python import checking and cleanup."""

    def __init__(
        self,
        check_mode: bool = True,
        verbose: bool = False,
        quiet: bool = False,
        remove_possible_reexports: bool = False,
    ):
        """
        Initialize the ImportChecker.

        Args:
            check_mode: If True, perform read-only analysis. If False, cleanup unused imports.
            verbose: Enable verbose output
            quiet: Suppress all human-readable stdout (used by ``--format json`` so
                stdout carries only the JSON document). Findings are still
                collected in ``self.findings``.
            remove_possible_reexports: Opt-in for --cleanup to also remove imports
                flagged as possibly-intentional (see
                ``_classify_intentional_imports``). Off by default: those imports
                are reported separately and left in place.
        """
        self.check_mode = check_mode
        self.verbose = verbose
        self.quiet = quiet
        self.remove_possible_reexports = remove_possible_reexports
        self.processed_files = 0
        self.total_issues = 0
        # Files with zero findings in --check mode (not printed by default; see
        # _report_check). Surfaced in the run summary as "N files clean".
        self.clean_files = 0
        # Machine-readable findings, collected regardless of output format.
        self.findings: List[Dict[str, Any]] = []

    def log_verbose(self, message: str) -> None:
        """Print verbose message if verbose mode is enabled (and not quiet)."""
        if self.verbose and not self.quiet:
            print(f"[VERBOSE] {message}")

    def _record_findings(self, file_path: Path, unused_imports: List[ImportInfo]) -> None:
        """Append one finding per unused import to the machine-readable list.

        ``line`` is the name's own real line (``name_line``), not the opening
        line of a multi-line statement. Imports flagged as possibly-intentional
        (see ``_classify_intentional_imports``) are recorded under a distinct,
        lower ``possible-intentional-import`` severity so a JSON/CI consumer
        can tell "clear dead code" apart from "review before removing" --
        moonlitlabs/pycheck#26.
        """
        display_path = self._display_path(file_path)
        for import_info in unused_imports:
            if import_info.possibly_intentional:
                self.findings.append(
                    {
                        "code": "possible-intentional-import",
                        "file": display_path,
                        "line": import_info.name_line,
                        "message": (
                            f"possibly-intentional import ({import_info.intentional_reason}): "
                            f"{self._describe_unused(import_info)}"
                        ),
                        "severity": "warning",
                    }
                )
            else:
                self.findings.append(
                    {
                        "code": "unused-import",
                        "file": display_path,
                        "line": import_info.name_line,
                        "message": f"unused import: {self._describe_unused(import_info)}",
                        # Unused imports block the gate (exit 1) in check mode, so
                        # they are reported as errors, mirroring the validator
                        # severity model.
                        "severity": "error",
                    }
                )

    @staticmethod
    def _alias_line(node: "ast.stmt", alias: ast.alias) -> int:
        """The physical line a single import name/alias appears on.

        ``ast.alias`` only gained its own ``lineno`` in Python 3.10 (position
        info previously lived solely on the parent ``Import``/``ImportFrom``
        node); on 3.9 -- the tool's minimum supported version -- every alias
        falls back to the statement's opening line, same as before.
        """
        return getattr(alias, "lineno", None) or node.lineno

    def extract_imports_from_ast(self, tree: ast.AST) -> List[ImportInfo]:
        """
        Extract all import statements from an AST.

        Args:
            tree: The AST tree to analyze

        Returns:
            List of ImportInfo objects containing import details
        """
        imports = []
        shared_lines = self._shared_statement_lines(tree)
        sole_block_lines = self._sole_block_import_lines(tree)

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                # Handle 'import module' statements (may list several modules).
                all_names = [alias.name for alias in node.names]
                all_aliases = [alias.asname for alias in node.names]
                for alias in node.names:
                    import_info = ImportInfo(
                        module=alias.name,
                        names=[],  # Empty for regular imports
                        alias=alias.asname,
                        line_number=node.lineno,
                        is_from_import=False,
                        name_line=self._alias_line(node, alias),
                    )
                    # Record the modules/aliases sharing this line so cleanup can
                    # partially rewrite `import a, b` instead of dropping the line.
                    import_info.all_names_on_line = all_names
                    import_info.all_aliases_on_line = all_aliases
                    import_info.shares_line = node.lineno in shared_lines
                    import_info.sole_in_block = node.lineno in sole_block_lines
                    imports.append(import_info)

            elif isinstance(node, ast.ImportFrom):
                # Handle 'from module import name' statements. Preserve the
                # relative-import level (leading dots) so the module round-trips:
                # dropping node.level turns `from .pkg import x` into the wrong
                # absolute module (or an unparseable `from  import x`) on cleanup.
                module_name = "." * node.level + (node.module or "")

                # `from __future__ import ...` are compiler directives, not real
                # imports — they're never referenced by name, so never "unused".
                if module_name == "__future__":
                    continue

                # Store all names from this import in a single ImportInfo object
                all_names = [alias.name for alias in node.names]
                all_aliases = [alias.asname for alias in node.names]

                # Create individual ImportInfo objects for analysis
                for alias in node.names:
                    import_info = ImportInfo(
                        module=module_name,
                        names=[alias.name],
                        alias=alias.asname,
                        line_number=node.lineno,
                        is_from_import=True,
                        name_line=self._alias_line(node, alias),
                    )
                    # Store reference to all names on the same line for cleanup
                    import_info.all_names_on_line = all_names
                    import_info.all_aliases_on_line = all_aliases
                    import_info.shares_line = node.lineno in shared_lines
                    import_info.sole_in_block = node.lineno in sole_block_lines
                    imports.append(import_info)

        return imports

    @staticmethod
    def _sole_block_import_lines(tree: ast.AST) -> Set[int]:
        """Line numbers of imports that are the only statement in a nested block.

        Removing such an import would leave an empty block body (e.g. an
        ``if TYPE_CHECKING:`` guard or a function body) that no longer parses.
        The module body is exempt — an empty module is valid Python.
        """
        lines: Set[int] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Module):
                continue
            for field in ("body", "orelse", "finalbody"):
                block = getattr(node, field, None)
                if isinstance(block, list) and len(block) == 1:
                    stmt = block[0]
                    if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                        lines.add(stmt.lineno)
        return lines

    @staticmethod
    def _shared_statement_lines(tree: ast.AST) -> Set[int]:
        """Line numbers that begin more than one statement (e.g. ``import os; f()``).

        An import sharing its line with another statement cannot be removed or
        rewritten safely — dropping the physical line would delete the neighbour
        too — so cleanup leaves these imports in place.
        """
        counts: Dict[int, int] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.stmt):
                counts[node.lineno] = counts.get(node.lineno, 0) + 1
        return {line for line, count in counts.items() if count > 1}

    def extract_name_references(self, tree: ast.AST) -> Set[str]:
        """
        Extract all name references from an AST (excluding imports).

        Args:
            tree: The AST tree to analyze

        Returns:
            Set of referenced names
        """
        references: Set[str] = set()
        cast_names = _collect_cast_aliases(tree)
        _NameReferenceVisitor(references, cast_names).visit(tree)
        return references

    def analyze_imports(
        self, imports: List[ImportInfo], references: Set[str]
    ) -> Tuple[List[ImportInfo], List[ImportInfo]]:
        """
        Analyze imports to determine which are used and which are unused.

        Args:
            imports: List of ImportInfo objects
            references: Set of names referenced in the code

        Returns:
            Tuple of (used_imports, unused_imports)
        """
        used_imports: List[ImportInfo] = []
        unused_imports: List[ImportInfo] = []

        for import_info in imports:
            import_info.used = self._import_is_used(import_info, references)
            (used_imports if import_info.used else unused_imports).append(import_info)

        return used_imports, unused_imports

    @staticmethod
    def _is_reexport_alias(import_info: ImportInfo) -> bool:
        """True for a PEP 484 redundant alias marking an intentional re-export.

        ``from mod import Name as Name`` / ``import mod as mod`` — repeating the
        name in the ``as`` clause is the standard way (honoured by ruff, mypy and
        pyright) to declare a public re-export. Such an import is treated as used
        even when nothing else references it, so cleanup never deletes it.
        """
        if not import_info.alias:
            return False
        if import_info.is_from_import:
            return import_info.alias in import_info.names
        return import_info.alias == import_info.module

    @staticmethod
    def _import_is_used(import_info: ImportInfo, references: Set[str]) -> bool:
        """Return True if an import (or its alias) is referenced in the code."""
        if import_info.is_from_import:
            # `from module import *` exposes an unknowable set of names, so it can
            # never be proven unused — treat it as always used (pyflakes does the
            # same). Otherwise cleanup would delete a live wildcard import.
            if "*" in import_info.names:
                return True
            # A redundant alias (`from m import X as X`) is an explicit re-export.
            if ImportChecker._is_reexport_alias(import_info):
                return True
            # 'from module import name' — any imported name (or its alias) used.
            return any((import_info.alias or name) in references for name in import_info.names)

        # A redundant alias (`import os as os`) is an explicit re-export.
        if ImportChecker._is_reexport_alias(import_info):
            return True
        # 'import module' — match the alias/module, including dotted access.
        check_name = import_info.alias if import_info.alias else import_info.module
        module_base = check_name.split(".")[0]
        return module_base in references or check_name in references

    @staticmethod
    def _bound_name(import_info: ImportInfo) -> str:
        """The local name an import binds (what a reference must use to reach it)."""
        if import_info.is_from_import:
            return import_info.alias or (import_info.names[0] if import_info.names else "")
        return import_info.alias or import_info.module.split(".")[0]

    def _refine_with_scopes(
        self,
        tree: ast.AST,
        used_imports: List[ImportInfo],
        unused_imports: List[ImportInfo],
    ) -> Tuple[List[ImportInfo], List[ImportInfo]]:
        """Downgrade flat-"used" imports that scope analysis proves are unused.

        The flat pass (:meth:`analyze_imports`) treats a name loaded *anywhere* as
        a use, so it can miss an import shadowed by a parameter or one used only in
        an unrelated scope. This applies Python's scoping rules to move such
        provably-unused imports to the unused list. It is strictly one-directional
        (only used -> unused) and never touches a name that is protected
        (``__all__`` / forward reference / ``global`` / ``nonlocal``), a star
        import, or a redundant-alias re-export, so it cannot turn a genuine use
        into a removal. Any failure in the analysis leaves the flat result.
        """
        try:
            used_keys, protected = scoped_import_usage(tree)
        except Exception:  # pragma: no cover - defensive: never worse than flat
            return used_imports, unused_imports

        still_used: List[ImportInfo] = []
        newly_unused: List[ImportInfo] = []
        for import_info in used_imports:
            bound = self._bound_name(import_info)
            resolves = (import_info.line_number, bound) in used_keys
            if bound == "*" or not bound or bound in protected or resolves or self._is_reexport_alias(import_info):
                still_used.append(import_info)
            else:
                import_info.used = False
                newly_unused.append(import_info)
        return still_used, unused_imports + newly_unused

    @staticmethod
    def _classify_intentional_imports(file_path: Path, unused_imports: List[ImportInfo]) -> None:
        """Flag unused imports that match a likely-intentional shape.

        Static analysis cannot prove an import is dead code: a module imported
        purely to run its side effects at import time (e.g. a decorator that
        registers a plugin/tool) or re-exported for a package's public API is
        indistinguishable, by reference-counting alone, from a stale import --
        both are simply "never referenced by name". Calling either "unused" is
        a false positive, and since --cleanup acts on the same analysis,
        following that advice can delete a live registration import and break
        the program at runtime (moonlitlabs/pycheck#26). This narrows to shapes
        where guessing "intentional" is a safe bet, and marks matches so they
        are reported separately and never auto-removed without the
        ``--remove-possible-reexports`` opt-in:

          * ``__init__.py`` -- imports there are overwhelmingly re-exports of
            the package's public API.
          * a bare ``import pkg.sub`` (dotted, whole-module, no ``from``) that
            is never attribute-accessed -- the common shape for a side-effect
            import (e.g. a Django-style ``import myapp.signal_handlers``).
            A single-segment ``import os`` is deliberately excluded: an unused
            top-level import like that is far more often simple dead code.
          * a ``from pkg import a, b, c`` statement where *every* name is
            unused (>= 3 names) -- a statement with some names used and others
            not is ordinary dead code, but one that is unused in its entirety
            is the shape a plugin/tool-registry import takes: each bound name
            exists only to trigger a decorator side effect, never to be
            referenced by its local identifier (the ticket's own repro: an
            8-name ``from ancestry_mcp.tools import auth, ..., trees_write``).

        Names re-exported via ``__all__`` never reach this method at all --
        ``analyze_imports``/``_refine_with_scopes`` already treat them as used.
        """
        is_init = file_path.name == "__init__.py"

        from_unused_by_line: Dict[int, List[ImportInfo]] = {}
        for import_info in unused_imports:
            if import_info.is_from_import:
                from_unused_by_line.setdefault(import_info.line_number, []).append(import_info)
        bulk_lines = {
            line
            for line, group in from_unused_by_line.items()
            if len(group[0].all_names_on_line) >= 3 and len(group) == len(group[0].all_names_on_line)
        }

        for import_info in unused_imports:
            if is_init:
                import_info.possibly_intentional = True
                import_info.intentional_reason = "package __init__.py (likely intentional re-export)"
            elif not import_info.is_from_import and "." in import_info.module:
                import_info.possibly_intentional = True
                import_info.intentional_reason = (
                    "dotted module import, never attribute-accessed (possible side-effect import)"
                )
            elif import_info.is_from_import and import_info.line_number in bulk_lines:
                import_info.possibly_intentional = True
                import_info.intentional_reason = (
                    "every name in this multi-import statement is unused (possible plugin/registration import)"
                )

    def remove_unused_imports(self, content: str, unused_imports: List[ImportInfo]) -> str:
        """
        Remove unused import lines from file content while preserving formatting.
        Handles partial removal for multi-name imports.

        Args:
            content: Original file content as string
            unused_imports: List of ImportInfo objects for unused imports

        Returns:
            Modified content with unused imports removed
        """
        # Never touch an import whose removal would corrupt surrounding code
        # (shares its line with another statement, or is a block's sole body).
        removable = [imp for imp in unused_imports if imp.safe_to_remove]
        if not removable:
            return content

        lines = content.splitlines(keepends=True)
        from_by_line, plain_by_line = self._partition_unused(removable)
        lines_to_remove: Set[int] = set()

        # Rewrite each statement that needs partial removal, keeping used names.
        for line_number, unused_from_line in from_by_line.items():
            self._rewrite_from_import(lines, line_number, unused_from_line, lines_to_remove)
        for line_number, unused_plain_line in plain_by_line.items():
            self._rewrite_plain_import(lines, line_number, unused_plain_line, lines_to_remove)

        string_lines = self._multiline_string_lines(content)
        return self._finalize_lines(lines, lines_to_remove, string_lines)

    @staticmethod
    def _partition_unused(
        unused_imports: List[ImportInfo],
    ) -> Tuple[Dict[int, List[ImportInfo]], Dict[int, List[ImportInfo]]]:
        """Group unused imports by 1-based line number, split by statement kind.

        Returns ``(from_by_line, plain_by_line)``. Both ``from module import ...``
        and plain ``import a, b`` statements can list several names and span
        multiple physical lines, so each is rewritten in place rather than having
        its line dropped wholesale (which would delete a used name sharing it).
        """
        from_by_line: Dict[int, List[ImportInfo]] = {}
        plain_by_line: Dict[int, List[ImportInfo]] = {}
        for import_info in unused_imports:
            bucket = from_by_line if import_info.is_from_import else plain_by_line
            bucket.setdefault(import_info.line_number, []).append(import_info)
        return from_by_line, plain_by_line

    def _rewrite_from_import(
        self,
        lines: List[str],
        line_number: int,
        unused_from_line: List[ImportInfo],
        lines_to_remove: Set[int],
    ) -> None:
        """Rewrite a single from-import statement in place, dropping unused names.

        A from-import may span several physical lines (parenthesized or
        backslash-continued); continuation lines are removed and the statement is
        rewritten on its first line, or removed entirely if nothing remains.
        """
        start_idx = line_number - 1  # 0-based
        if not (0 <= start_idx < len(lines)):
            return

        end_idx = self._find_statement_span(lines, start_idx)
        original_line = lines[start_idx]
        all_names = unused_from_line[0].all_names_on_line
        all_aliases = unused_from_line[0].all_aliases_on_line
        # Match on the (name, alias) pair so `path as p1, path as p2` — which
        # share a name but are distinct imports — drop only the unused alias.
        unused_pairs = {(imp.names[0], imp.alias) for imp in unused_from_line}

        remaining_names = [
            f"{name} as {all_aliases[i]}" if all_aliases[i] else name
            for i, name in enumerate(all_names)
            if (name, all_aliases[i]) not in unused_pairs
        ]

        # Drop every continuation line of the statement.
        for idx in range(start_idx + 1, end_idx + 1):
            lines_to_remove.add(idx)

        if not remaining_names:
            # All names were unused — remove the entire statement.
            lines_to_remove.add(start_idx)
            return

        # Preserve the parenthesized multi-line layout when a kept name carries
        # an inline comment, so the comment survives (the single-line collapse
        # below would otherwise drop every continuation-line comment).
        if end_idx > start_idx and self._preserve_multiline_from_import(
            lines, start_idx, end_idx, unused_pairs, lines_to_remove
        ):
            return

        module_name = unused_from_line[0].module
        new_import_line = f"from {module_name} import {', '.join(remaining_names)}"
        indent = original_line[: len(original_line) - len(original_line.lstrip())]
        newline = "\r\n" if original_line.endswith("\r\n") else "\n"

        # Preserve an inline comment only for single-line statements.
        comment = ""
        if end_idx == start_idx and "#" in original_line:
            comment = original_line[original_line.find("#") :].rstrip("\r\n")

        if comment:
            lines[start_idx] = f"{indent}{new_import_line}  {comment}{newline}"
        else:
            lines[start_idx] = f"{indent}{new_import_line}{newline}"

    @staticmethod
    def _from_entry_pair(code: str) -> Optional[Tuple[str, Optional[str]]]:
        """Parse a single ``name``/``name as alias`` entry into a (name, alias) pair."""
        entry = code.split("#", 1)[0].strip().rstrip(",").strip()
        if not entry:
            return None
        if " as " in entry:
            name, _, alias = entry.partition(" as ")
            return name.strip(), alias.strip() or None
        parts = entry.split()
        return (parts[0], None) if len(parts) == 1 else None

    def _preserve_multiline_from_import(
        self,
        lines: List[str],
        start_idx: int,
        end_idx: int,
        unused_pairs: Set[Tuple[str, Optional[str]]],
        lines_to_remove: Set[int],
    ) -> bool:
        """Drop only the unused-name lines of a parenthesized multi-line import.

        Handles the common one-name-per-line layout where the opening line ends
        with ``(``, the closing line is just ``)``, and each middle line holds a
        single name. Returns True (and keeps the layout, comments intact) only
        when a kept name carries an inline comment; otherwise returns False so
        the caller falls back to the single-line collapse.
        """
        opening = lines[start_idx].split("#", 1)[0].rstrip()
        closing = lines[end_idx].split("#", 1)[0].strip()
        if not opening.endswith("(") or not closing.startswith(")"):
            return False

        keep_indices: Set[int] = set()
        remove_indices: Set[int] = set()
        for idx in range(start_idx + 1, end_idx):
            pair = self._from_entry_pair(lines[idx])
            if pair is None:
                return False  # unclassifiable line — bail to the safe collapse
            (remove_indices if pair in unused_pairs else keep_indices).add(idx)

        # Only worth preserving the layout when a kept line has a comment to save.
        if not keep_indices or not any("#" in lines[idx] for idx in keep_indices):
            return False

        lines_to_remove.discard(start_idx)
        lines_to_remove.discard(end_idx)
        for idx in keep_indices:
            lines_to_remove.discard(idx)
        for idx in remove_indices:
            lines_to_remove.add(idx)
        return True

    def _rewrite_plain_import(
        self,
        lines: List[str],
        line_number: int,
        unused_on_line: List[ImportInfo],
        lines_to_remove: Set[int],
    ) -> None:
        """Rewrite a plain ``import a, b`` statement in place, dropping unused modules.

        The plain-import analogue of :meth:`_rewrite_from_import`. A single
        ``import`` statement may list several comma-separated modules and be
        backslash-continued across physical lines; only when every module on it
        is unused is the whole statement removed, otherwise the used modules are
        kept. This avoids deleting a used module (or an orphaned continuation
        line) when just one name on the statement is unused.
        """
        start_idx = line_number - 1  # 0-based
        if not (0 <= start_idx < len(lines)):
            return

        end_idx = self._find_statement_span(lines, start_idx)
        original_line = lines[start_idx]
        all_names = unused_on_line[0].all_names_on_line
        all_aliases = unused_on_line[0].all_aliases_on_line
        # Match on the (module, alias) pair so `import os as a, os as b` drops
        # only the unused alias rather than every occurrence of the module.
        unused_pairs = {(imp.module, imp.alias) for imp in unused_on_line}

        remaining = [
            f"{name} as {all_aliases[i]}" if all_aliases[i] else name
            for i, name in enumerate(all_names)
            if (name, all_aliases[i]) not in unused_pairs
        ]

        # Drop every continuation line of the statement.
        for idx in range(start_idx + 1, end_idx + 1):
            lines_to_remove.add(idx)

        if not remaining:
            # Every module on the statement was unused — remove it entirely.
            lines_to_remove.add(start_idx)
            return

        indent = original_line[: len(original_line) - len(original_line.lstrip())]
        newline = "\r\n" if original_line.endswith("\r\n") else "\n"
        new_import_line = f"import {', '.join(remaining)}"

        # Preserve an inline comment only for single-line statements.
        comment = ""
        if end_idx == start_idx and "#" in original_line:
            comment = original_line[original_line.find("#") :].rstrip("\r\n")

        if comment:
            lines[start_idx] = f"{indent}{new_import_line}  {comment}{newline}"
        else:
            lines[start_idx] = f"{indent}{new_import_line}{newline}"

    @staticmethod
    def _multiline_string_lines(content: str) -> Set[int]:
        """0-based indices of physical lines that lie inside a multi-line string.

        Blank lines inside triple-quoted strings must never be collapsed, or the
        string's value would change. Only strings spanning more than one physical
        line can contain a blank line, so single-line strings are ignored.
        """
        string_lines: Set[int] = set()
        try:
            for tok in tokenize.generate_tokens(io.StringIO(content).readline):
                if tok.type == tokenize.STRING and tok.end[0] > tok.start[0]:
                    for lineno in range(tok.start[0], tok.end[0] + 1):
                        string_lines.add(lineno - 1)  # 0-based
        except (tokenize.TokenError, SyntaxError):
            # Tokenizing failed (already-odd source); collapse nothing to be safe.
            # (IndentationError is a SyntaxError subclass, so it is covered too.)
            pass
        return string_lines

    @staticmethod
    def _finalize_lines(lines: List[str], lines_to_remove: Set[int], string_lines: Set[int]) -> str:
        """Drop removed lines and collapse only removal-seam blank runs to <=2.

        A run of blank lines is collapsed only when it borders (or spans) a
        removed line, so blank runs in untouched code keep their original
        spacing; blank lines inside multi-line strings are never collapsed.
        """
        kept = [(i, line) for i, line in enumerate(lines) if i not in lines_to_remove]
        result: List[str] = []
        run: List[Tuple[int, str]] = []

        def flush() -> None:
            if not run:
                return
            lo, hi = run[0][0], run[-1][0]
            # A seam is a removed line adjacent to, or interspersed within, the run.
            seam = any(idx in lines_to_remove for idx in range(lo - 1, hi + 2))
            if seam and len(run) > 2:
                result.extend(line for _, line in run[:2])
            else:
                result.extend(line for _, line in run)

        for idx, line in kept:
            if line.strip() == "" and idx not in string_lines:
                run.append((idx, line))
            else:
                flush()
                run = []
                result.append(line)
        flush()
        return "".join(result)

    def _find_statement_span(self, lines: List[str], start_idx: int) -> int:
        """
        Find the index of the last physical line of an import statement that
        begins at ``start_idx``.

        Handles parenthesized (``from x import (a, b)``) and backslash-continued
        statements that span multiple physical lines.

        Args:
            lines: List of file lines
            start_idx: Index of the statement's first line

        Returns:
            Index of the statement's final line
        """
        depth = 0
        idx = start_idx
        while idx < len(lines):
            code = lines[idx].split("#", 1)[0]
            depth += code.count("(") - code.count(")")
            continues = code.rstrip().endswith("\\")
            if depth <= 0 and not continues:
                return idx
            idx += 1
        return len(lines) - 1

    @staticmethod
    def _format_import(import_info: ImportInfo) -> str:
        """Render an ImportInfo back to its source-like statement string."""
        if import_info.is_from_import:
            import_str = f"from {import_info.module} import {', '.join(import_info.names)}"
        else:
            import_str = f"import {import_info.module}"
        if import_info.alias:
            import_str += f" as {import_info.alias}"
        return import_str

    @staticmethod
    def _describe_unused(import_info: ImportInfo) -> str:
        """Human-readable "name + origin" description of an unused import.

        Unlike :meth:`_format_import`, this never pretends a synthesized
        single-name statement (e.g. ``from x import c``) is literally present
        in the source: a multi-line ``from x import (a, b, c)`` never contains
        that text on any one physical line, so reporting it that way is
        misleading, especially once paired with the name's own real line
        number (see ``ImportInfo.name_line``).
        """
        if import_info.is_from_import:
            name = import_info.names[0] if import_info.names else ""
            shown = f"{name} as {import_info.alias}" if import_info.alias else name
            return f"{shown}  (from {import_info.module})"
        shown = f"{import_info.module} as {import_info.alias}" if import_info.alias else import_info.module
        return f"import {shown}"

    @staticmethod
    def _plural(count: int, word: str) -> str:
        """Pluralize ``word`` by simple 's'-suffix unless ``count`` is exactly 1."""
        return word if count == 1 else f"{word}s"

    @staticmethod
    def _display_path(path: Path) -> str:
        """See :func:`display_path` (kept as a method for the existing call sites)."""
        return display_path(path)

    def _read_and_parse(self, file_path: Path) -> Tuple[str, ast.AST, str]:
        """Read a file and parse it into an AST.

        Reads UTF-8 with a latin-1 fallback, and returns the encoding that
        succeeded so cleanup can write the file back the same way instead of
        re-encoding it as UTF-8. ``newline=""`` preserves the original line
        endings (CRLF is not silently rewritten to LF).
        """
        encoding = "utf-8"
        try:
            with open(file_path, "r", encoding="utf-8", newline="") as file:
                content = file.read()
        except UnicodeDecodeError:
            # Retry with a permissive encoding if UTF-8 fails.
            encoding = "latin-1"
            with open(file_path, "r", encoding="latin-1", newline="") as file:
                content = file.read()
        try:
            tree = ast.parse(content, filename=str(file_path))
        except SyntaxError as e:
            raise ImportCheckerError(f"Syntax error in {file_path}: {e}")
        return content, tree, encoding

    def _report_check(self, file_path: Path, used_imports: List[ImportInfo], unused_imports: List[ImportInfo]) -> None:
        """Print read-only analysis results for one file.

        Quiet by default: a clean file (no findings) prints nothing unless
        ``--verbose`` is set, so a run over a large tree is not dominated by
        "Analyzing: .../No unused imports found" noise for the files that need
        no attention; ``run`` reports the clean-file count in its summary
        instead. Definite unused imports and possibly-intentional ones (see
        ``_classify_intentional_imports``) are listed in separate, clearly
        labelled sections.
        """
        if self.quiet:
            return

        definite = [imp for imp in unused_imports if not imp.possibly_intentional]
        hedged = [imp for imp in unused_imports if imp.possibly_intentional]
        display_path = self._display_path(file_path)

        if not definite and not hedged:
            self.clean_files += 1
            if self.verbose:
                print(f"Analyzing: {display_path}")
                print("  No unused imports found")
            return

        print(f"Analyzing: {display_path}")
        if definite:
            self._print_import_section(
                f"  Found {len(definite)} unused {self._plural(len(definite), 'import')}:", definite
            )
        if hedged:
            self._print_import_section(
                f"  {len(hedged)} possibly-intentional {self._plural(len(hedged), 'import')} "
                "(side-effect / re-export -- not removed by --cleanup unless "
                "--remove-possible-reexports is set; verify before deleting):",
                hedged,
                with_reason=True,
            )

        if self.verbose:
            print(f"  Used imports: {len(used_imports)}")
            for import_info in used_imports:
                print(f"    Line {import_info.name_line}: {self._format_import(import_info)}")

    def _report_cleanup(
        self,
        file_path: Path,
        content: str,
        unused_imports: List[ImportInfo],
        encoding: str = "utf-8",
    ) -> None:
        """Remove unused imports from a file (with backup) and print results.

        Imports flagged as possibly-intentional (side-effect / re-export --
        see ``_classify_intentional_imports``) are never removed here unless
        ``self.remove_possible_reexports`` was explicitly opted into; they are
        reported in their own section instead of being silently deleted, so
        following the default cleanup advice cannot break a program that
        relies on one of them at runtime (moonlitlabs/pycheck#26).
        """
        display_path = self._display_path(file_path)
        if not self.quiet:
            print(f"Cleaning: {display_path}")
        if not unused_imports:
            if not self.quiet:
                print("  No unused imports to remove")
            return

        # Imports whose removal would corrupt code are reported but left untouched.
        unsafe = [imp for imp in unused_imports if not imp.safe_to_remove]
        hedged = [
            imp
            for imp in unused_imports
            if imp.safe_to_remove and imp.possibly_intentional and not self.remove_possible_reexports
        ]
        removable = [
            imp
            for imp in unused_imports
            if imp.safe_to_remove and (not imp.possibly_intentional or self.remove_possible_reexports)
        ]

        if removable:
            self._apply_cleanup_removal(file_path, content, removable, encoding)

        if hedged and not self.quiet:
            self._print_import_section(
                f"  Kept {len(hedged)} possibly-intentional {self._plural(len(hedged), 'import')} "
                "(pass --remove-possible-reexports to remove):",
                hedged,
                with_reason=True,
            )

        if unsafe and not self.quiet:
            self._print_import_section("  Left in place (unsafe to auto-remove):", unsafe)

    def _apply_cleanup_removal(self, file_path: Path, content: str, removable: List[ImportInfo], encoding: str) -> None:
        """Back up, rewrite and print the results for the safely-removable imports."""
        if not self.quiet:
            print(f"  Removing {len(removable)} unused {self._plural(len(removable), 'import')}")

        # Create a backup before modifying.
        backup_path = file_path.with_suffix(file_path.suffix + ".backup")
        self.log_verbose(f"Creating backup: {backup_path}")
        shutil.copy2(file_path, backup_path)

        modified_content = self.remove_unused_imports(content, removable)
        # Write back with the encoding we read and without newline translation,
        # so line endings and non-UTF-8 bytes are preserved.
        with open(file_path, "w", encoding=encoding, newline="") as file:
            file.write(modified_content)

        if not self.quiet:
            self._print_import_section("  Removed imports:", removable)
            print(f"  Backup saved as: {self._display_path(backup_path)}")

    def _print_import_section(self, header: str, imports: List[ImportInfo], with_reason: bool = False) -> None:
        """Print a labelled ``Line N: description`` list of imports."""
        print(header)
        for import_info in imports:
            suffix = f" [{import_info.intentional_reason}]" if with_reason else ""
            print(f"    Line {import_info.name_line}: {self._describe_unused(import_info)}{suffix}")

    def process_file(self, file_path: Path) -> None:
        """
        Process a single Python file for import analysis.

        Args:
            file_path: Path to the Python file to process

        Raises:
            ImportCheckerError: If file processing fails
        """
        try:
            self.log_verbose(f"Processing file: {file_path}")

            # Validate file exists and is readable
            if not file_path.exists():
                raise ImportCheckerError(f"File not found: {file_path}")

            if not file_path.is_file():
                raise ImportCheckerError(f"Path is not a file: {file_path}")

            # Check if file is a Python file. Spelled out rather than read from
            # ``PYTHON_SUFFIXES`` ON PURPOSE: this is the SECOND, independent
            # guard keeping ``--cleanup`` off a ``.pyi``, and widening the
            # constant (which ``--imports`` did want widened) must not widen
            # this too. A stub exists to re-export, so "unused" there does not
            # mean what it means here, and a rewrite deletes API rather than
            # dead code. Pinned at CLI altitude by
            # ``test_cleanup_over_a_tree_of_stubs_rewrites_none_of_them``.
            if file_path.suffix not in [".py", ".pyw"]:
                self.log_verbose(f"Skipping non-Python file: {file_path}")
                return

            content, tree, encoding = self._read_and_parse(file_path)

            imports = self.extract_imports_from_ast(tree)
            references = self.extract_name_references(tree)
            self.log_verbose(f"Found {len(imports)} imports and {len(references)} name references")

            used_imports, unused_imports = self.analyze_imports(imports, references)
            used_imports, unused_imports = self._refine_with_scopes(tree, used_imports, unused_imports)
            self._classify_intentional_imports(file_path, unused_imports)

            self.processed_files += 1
            self.total_issues += len(unused_imports)
            self._record_findings(file_path, unused_imports)

            if self.check_mode:
                self._report_check(file_path, used_imports, unused_imports)
            else:
                self._report_cleanup(file_path, content, unused_imports, encoding)

        except PermissionError as e:
            raise ImportCheckerError(f"Permission denied accessing file {file_path}: {e}")
        except Exception as e:
            raise ImportCheckerError(f"Error processing file {file_path}: {e}")

    # Directory names never scanned during a recursive walk (in addition to any
    # dot-prefixed / hidden directory). Applied to directory components *below*
    # the target by ``_walkable_dirs``, so pointing the tool at a path that
    # itself sits under a dot-directory still works.
    _EXCLUDED_DIRS = frozenset({"venv", "node_modules", "site-packages", "__pycache__"})

    def process_directory(self, directory_path: Path, recursive: bool = True) -> None:
        """
        Process all Python files in a directory.

        Args:
            directory_path: Path to the directory to process
            recursive: If True, process subdirectories recursively

        Raises:
            ImportCheckerError: If directory processing fails
        """
        try:
            self.log_verbose(f"Processing directory: {directory_path}")

            if not directory_path.exists():
                raise ImportCheckerError(f"Directory not found: {directory_path}")

            if not directory_path.is_dir():
                raise ImportCheckerError(f"Path is not a directory: {directory_path}")

            python_files = self._discover_python_files(directory_path, recursive)
            if not python_files:
                if not self.quiet:
                    print(f"No Python files found in: {directory_path}")
                return

            self.log_verbose(f"Found {len(python_files)} Python files")
            self._process_files(python_files)

        except PermissionError as e:
            raise ImportCheckerError(f"Permission denied accessing directory {directory_path}: {e}")
        except Exception as e:
            raise ImportCheckerError(f"Error processing directory {directory_path}: {e}")

    def _discover_python_files(self, directory_path: Path, recursive: bool) -> List[Path]:
        """See :func:`discover_python_files` (kept as a method for existing call sites)."""
        return discover_python_files(directory_path, recursive)

    def _process_files(self, python_files: List[Path]) -> None:
        """Process every file, surfacing per-file failures together at the end.

        One unreadable / syntax-error file must not abort the run and leave the
        rest unprocessed, so failures are collected and raised as a single
        operational error (exit 2) only after every file has been attempted.
        """
        failures: List[str] = []
        for file_path in python_files:
            try:
                self.process_file(file_path)
            except ImportCheckerError as e:
                failures.append(str(e))
                if not self.quiet:
                    print(f"  Skipping {file_path}: {e}")

        if failures:
            raise ImportCheckerError(f"{len(failures)} file(s) could not be processed: " + "; ".join(failures))

    def run(self, target_path: Path, recursive: bool = True) -> None:
        """
        Run the import checker on the specified target.

        Args:
            target_path: Path to file or directory to process
            recursive: If True and target is directory, process recursively

        Raises:
            ImportCheckerError: If processing fails
        """
        try:
            # Resolve the path to handle relative paths and symlinks
            resolved_path = target_path.resolve()

            if resolved_path.is_file():
                self.process_file(resolved_path)
            elif resolved_path.is_dir():
                self.process_directory(resolved_path, recursive)
            else:
                raise ImportCheckerError(f"Target path does not exist: {target_path}")

            # Print summary
            if not self.quiet:
                mode_str = "Analysis" if self.check_mode else "Cleanup"
                print(f"\n{mode_str} complete:")
                print(f"  Files processed: {self.processed_files}")
                print(f"  {self.total_issues} {self._plural(self.total_issues, 'unused import')} found")
                if self.check_mode and not self.verbose and self.clean_files:
                    print(f"  {self.clean_files} {self._plural(self.clean_files, 'file')} clean")
                if self.check_mode and self.total_issues > 0:
                    print(
                        f"\nRun 'import-checker --cleanup {target_path}' to fix "
                        "(writes a .backup beside each modified file; possibly-intentional "
                        "imports are left in place unless --remove-possible-reexports is also set)."
                    )

        except ImportCheckerError:
            raise
        except Exception as e:
            raise ImportCheckerError(f"Unexpected error during processing: {e}")


def display_path(path: Path) -> str:
    """``path`` relative to the current working directory when possible.

    Matches the JSON envelope's ``target`` convention (a relative target stays
    relative) instead of always showing the same long absolute prefix on every
    line. Falls back to the absolute path when ``path`` does not lie under the
    cwd (e.g. the target was given via an unrelated absolute path, or in tests
    using a tmp directory). Module-level so every mode -- including
    ``--imports``, which lives in its own module -- prints paths identically.
    """
    try:
        return str(path.relative_to(Path.cwd()))
    except ValueError:
        return str(path)


PYTHON_SUFFIXES = (".py", ".pyw")

# The suffixes the FACTS scan (``--imports``) reads: the executable ones plus
# ``.pyi`` stubs. A SEPARATE set on purpose -- ``--cleanup`` rewrites the files
# it picks up, and a stub is not a file this tool may edit (its imports feed a
# type checker, and "unused" there means something else entirely). Widening only
# the read-only mode keeps the rewriter's domain byte-identical while closing the
# hole where a distribution referenced solely from a stub appeared in NO list:
# not in ``imports``, not in ``unanalyzable``, and in no count -- silence, which
# is the one outcome the facts document exists to prevent. A stub parses with
# ``ast`` like any other module (naming one directly on the command line always
# did), so this is a discovery change, not a capability one.
FACTS_SUFFIXES = PYTHON_SUFFIXES + (".pyi",)


class UnanalyzablePath(NamedTuple):
    """Why one path could not be analyzed: a stable ``code`` and a human ``reason``.

    Two fields because they answer two different questions, and only one of them
    is a contract. ``reason`` is prose for a person -- it carries an interpreter
    message (``invalid syntax (line 12)``, ``Permission denied``) and is free to
    change wording. ``code`` is what a consumer BRANCHES on: a closed, stable set
    (``import_facts.UNANALYZABLE_CODES``), so degradation handling never has to
    string-match a sentence. The findings document already sets that bar with its
    rule-id registry; the facts document's ``unanalyzable`` is exactly the field a
    consumer's degradation handling depends on, so it gets the same treatment.
    """

    code: str
    reason: str


# Codes and reasons for a directory the walk did not look inside, passed to
# ``discover_python_files``'s ``on_skip``. ``--imports`` turns these into
# ``unanalyzable`` entries; the other modes ignore them, exactly as the old glob
# did. The file-level codes live with the document in ``import_facts``, which
# owns the whole registry.
SKIP_SYMLINKED_DIR = "symlinked directory not followed"
SKIP_UNLISTABLE_DIR = "unlistable directory"
CODE_SYMLINKED_DIRECTORY = "symlinked-directory"
CODE_UNLISTABLE_DIRECTORY = "unlistable-directory"


def discover_python_files(
    directory_path: Path,
    recursive: bool,
    on_skip: Optional[Callable[[Path, UnanalyzablePath], None]] = None,
    suffixes: Tuple[str, ...] = PYTHON_SUFFIXES,
) -> List[Path]:
    """Return sorted Python files under a directory, skipping vendored dirs.

    Sorted, so a scan's file order never depends on filesystem iteration order.
    Module-level so every mode picks files -- and skips the same hidden/vendored
    directories -- the same way.

    ``on_skip(path, UnanalyzablePath(code, reason))`` reports each directory the
    walk could not or would not look inside -- structured, so the consumer-facing
    code travels with the prose instead of being re-derived from it downstream.

    ``suffixes`` is what a mode reads: ``PYTHON_SUFFIXES`` for
    ``--check``/``--cleanup``, ``FACTS_SUFFIXES`` (which adds ``.pyi``) for the
    read-only ``--imports``. The parameter exists so the rewriting modes cannot
    inherit a widened set by accident.

    Walks with ``os.walk`` rather than ``Path.glob`` because glob is SILENT
    about what it could not look at: it swallows the ``OSError`` from an
    unreadable directory and never descends a symlinked one, so those files
    simply vanish from the scan. ``on_skip`` is how ``--imports`` can put such a
    directory in ``unanalyzable`` instead of letting a consumer read "no import
    of X" as evidence. Passing
    no callback (``--check`` / ``--cleanup``) keeps the old silent behaviour,
    and the returned file list is identical either way.

    Symlinked directories are deliberately NOT followed: a link can point
    outside the target (a whole stdlib) or into a cycle. They are reported as
    skipped instead, and naming one as the target scans it normally.
    """
    found: List[Path] = []
    for root, dirnames, filenames in os.walk(directory_path, onerror=_skip_walk_error(on_skip)):
        root_path = Path(root)
        dirnames[:] = _walkable_dirs(root_path, dirnames, recursive, on_skip)
        # `name.endswith`, not `Path(name).suffix`: a file named literally
        # `.py` is all stem and has no suffix by pathlib's reckoning, so the
        # suffix test drops it from every mode with no `unanalyzable` entry --
        # a file vanishing unremarked, which is the one thing this document
        # exists to prevent. `glob("*.py")` matched it before this walk.
        found.extend(root_path / name for name in filenames if name.endswith(suffixes))
    return sorted(found)


def _walkable_dirs(
    root: Path,
    dirnames: List[str],
    recursive: bool,
    on_skip: Optional[Callable[[Path, UnanalyzablePath], None]],
) -> List[str]:
    """Subdirectories to descend into, reporting the ones deliberately skipped.

    Hidden and vendored directories are excluded by policy (documented, not a
    failure), so they are not reported; a symlinked directory is a gap in the
    search, so it is. With ``recursive=False`` nothing is descended and nothing
    is reported -- the user asked for the top level only.
    """
    if not recursive:
        return []
    keep: List[str] = []
    for name in sorted(dirnames):
        if name.startswith(".") or name in ImportChecker._EXCLUDED_DIRS:
            continue
        child = root / name
        if child.is_symlink():
            if on_skip is not None:
                on_skip(child, UnanalyzablePath(CODE_SYMLINKED_DIRECTORY, SKIP_SYMLINKED_DIR))
            continue
        keep.append(name)
    return keep


def _skip_walk_error(on_skip: Optional[Callable[[Path, UnanalyzablePath], None]]) -> Callable[[OSError], None]:
    """``os.walk`` error handler that reports an unlistable directory."""

    def handle(error: OSError) -> None:
        if on_skip is None or not error.filename:
            return
        detail = error.strerror or type(error).__name__
        on_skip(
            Path(str(error.filename)),
            UnanalyzablePath(CODE_UNLISTABLE_DIRECTORY, f"{SKIP_UNLISTABLE_DIR}: {detail}"),
        )

    return handle


def validate_target_path(path_str: str) -> Path:
    """
    Validate and convert target path string to Path object.

    Args:
        path_str: String representation of the target path

    Returns:
        Path object for the target

    Raises:
        argparse.ArgumentTypeError: If path is invalid
    """
    try:
        path = Path(path_str)

        # Basic validation - detailed validation happens in ImportChecker
        if not path.exists():
            raise argparse.ArgumentTypeError(f"Path does not exist: {path_str}")

        return path

    except Exception as e:
        raise argparse.ArgumentTypeError(f"Invalid path '{path_str}': {e}")


def setup_argument_parser() -> argparse.ArgumentParser:
    """
    Set up and configure the command-line argument parser.

    Returns:
        Configured ArgumentParser instance
    """
    parser = argparse.ArgumentParser(
        prog="python-import-checker",
        description="Analyze and clean up unused imports in Python files",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s --check myfile.py                    # Analyze single file
  %(prog)s --check src/                         # Analyze directory recursively
  %(prog)s --cleanup --no-recursive src/       # Clean directory non-recursively
  %(prog)s --cleanup myfile.py --verbose       # Clean file with verbose output
  %(prog)s --validate .                        # Validate config artifacts in this directory
  %(prog)s --imports src/                      # Export import facts as JSON (no findings)
  %(prog)s --imports src/ --modules yaml,click # ...only these top-level modules
        """,
    )

    # Mode selection (mutually exclusive)
    mode_group = parser.add_mutually_exclusive_group(required=True)
    mode_group.add_argument(
        "--check", action="store_true", help="Perform read-only analysis of imports (no changes made)"
    )
    mode_group.add_argument("--cleanup", action="store_true", help="Remove unused imports from files (modifies files)")
    mode_group.add_argument(
        "--validate",
        action="store_true",
        help="Validate committed config artifacts (pyproject.toml, pip.conf, requirements.txt)",
    )
    mode_group.add_argument(
        "--imports",
        action="store_true",
        help=(
            "Export import facts as JSON (read-only, never a gate): every import site "
            "with its module, line, bindings, references, re-exports and attribute "
            "accesses, plus the files that could not be parsed. Always writes one JSON "
            "document to stdout (status goes to stderr); --format is not consulted."
        ),
    )

    # Target path (required)
    parser.add_argument("target", type=validate_target_path, help="Path to Python file or directory to process")

    # Optional arguments. Directory scans recurse by default; pass --no-recursive
    # to scan only the top level (``recursive`` defaults to True via store_false).
    parser.add_argument(
        "--no-recursive",
        dest="recursive",
        action="store_false",
        help="Scan only the top directory level (default: recurse into subdirectories)",
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="Enable verbose output")
    parser.add_argument(
        "--format",
        choices=["human", "json"],
        default="human",
        help=(
            "Output format (default: human). 'json' emits a single machine-readable "
            "JSON document to stdout with the full set of findings; stdout is kept "
            "clean (status/progress is routed to stderr)."
        ),
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        metavar="PATH",
        help=(
            "Path to a .dependably config (or the deprecated .dependably-check alias); "
            "default: discovered by walking up from the target"
        ),
    )
    parser.add_argument(
        "--fail-on",
        action="append",
        metavar="KEY=VALUE",
        default=None,
        help=(
            "CI gate (repeatable): exit 1 if a rule trips. "
            "severity=<critical|high|moderate|low|info> trips when any finding is "
            "at or above that level on the shared severity ladder; count=<N> trips "
            "when the total number of findings exceeds N. Additive to the default "
            "gate (unused imports / validation errors still gate on their own). "
            "Inert in --imports mode, which reports facts, not findings."
        ),
    )
    parser.add_argument(
        "--rule",
        action="append",
        metavar="ID:SEVERITY",
        default=None,
        help=(
            "Override a rule's severity for this run (repeatable), e.g. "
            "--rule pinned-versions:warn. SEVERITY is error, warn, or off; "
            "takes precedence over the .dependably rules map. Applies in "
            "--validate mode (inert in --check/--cleanup)."
        ),
    )
    parser.add_argument(
        "--modules",
        metavar="A,B,C",
        default=None,
        help=(
            "In --imports mode, emit only the sites whose top-level module is named "
            "(comma-separated). An emission filter for large trees: every scanned file "
            "is still listed and the facts of a kept site are unchanged. Inert in "
            "--check/--cleanup/--validate."
        ),
    )
    parser.add_argument(
        "--remove-possible-reexports",
        action="store_true",
        help=(
            "In --cleanup mode, also remove imports flagged as possibly-intentional "
            "(side-effect / re-export candidates: __init__.py, a dotted whole-module "
            "import, or a multi-name from-import that is entirely unused). Off by "
            "default -- review the 'possibly-intentional' report before opting in, "
            "since removing one of these can break code that relies on its import-time "
            "side effect."
        ),
    )
    parser.add_argument("--version", action="version", version=f"pycheck {__version__}")

    return parser


def _run_validate(
    target: Path,
    verbose: bool,
    config: Optional[Path] = None,
    output_format: str = "human",
    fail_on: Optional[List[Tuple[str, str]]] = None,
    recursive: bool = True,
    rule_overrides: Optional[Dict[str, str]] = None,
) -> int:
    """Dispatch --validate to the validators package (lazy import)."""
    try:
        from validators.runner import run_validators
    except ImportError:  # installed wheel (src.validators)
        from .validators.runner import run_validators
    if verbose:
        # In json mode keep stdout clean; status goes to stderr.
        stream = sys.stderr if output_format == "json" else sys.stdout
        print(f"Validating config artifacts under: {target}", file=stream)
    exit_code: int = run_validators(
        target,
        recursive=recursive,
        config_path=config,
        output_format=output_format,
        fail_on=fail_on,
        rule_overrides=rule_overrides,
    )
    return exit_code


def _run_imports(args: argparse.Namespace, modules: Optional[Set[str]] = None) -> int:
    """Dispatch --imports to the import-facts module (lazy import).

    Facts are not findings: this mode emits a sibling document type (see
    ``import_facts``) and is never a gate -- ``--fail-on`` is inert here, and an
    unanalyzable file is reported in the document rather than failing the run.
    """
    try:
        from import_facts import run_imports
    except ImportError:  # pragma: no cover - installed wheel (src.import_facts)
        from .import_facts import run_imports
    exit_code: int = run_imports(args.target, recursive=args.recursive, modules=modules, verbose=args.verbose)
    return exit_code


def _run_import_check(args: argparse.Namespace, fail_on: Optional[List[Tuple[str, str]]] = None) -> int:
    """Run the AST import checker in --check or --cleanup mode."""
    check_mode = args.check
    json_mode = args.format == "json"
    if args.verbose:
        mode_str = "check" if check_mode else "cleanup"
        # Route status to stderr in json mode so stdout carries only the document.
        stream = sys.stderr if json_mode else sys.stdout
        print(f"Running in {mode_str} mode on: {args.target}", file=stream)
        print(f"Recursive: {args.recursive}", file=stream)

    checker = ImportChecker(
        check_mode=check_mode,
        verbose=args.verbose,
        quiet=json_mode,
        remove_possible_reexports=args.remove_possible_reexports,
    )
    checker.run(target_path=args.target, recursive=args.recursive)

    # In check mode, exit non-zero when unused imports are found so the tool can
    # gate CI / git hooks (linter convention). Cleanup mode returns 0 — it has
    # already removed them.
    exit_code = EXIT_FINDINGS if (check_mode and checker.total_issues > 0) else EXIT_OK

    # The unified --fail-on gate is additive: it can only escalate a clean run to
    # a finding (exit 1); it never relaxes the default gate above.
    if exit_code == EXIT_OK and gate_trips(checker.findings, fail_on or []):
        exit_code = EXIT_FINDINGS

    if json_mode:
        emit_json(
            build_json_report(
                target=args.target,
                scanned=checker.processed_files,
                raw_findings=checker.findings,
                category="lint",
                exit_code=exit_code,
            )
        )

    return exit_code


def main() -> int:
    """
    Main entry point for the CLI application.

    Returns:
        Exit code: 0 clean, 1 findings (block), 2 usage/operational error.
    """
    try:
        parser = setup_argument_parser()
        args = parser.parse_args()

        # Validate the unified --fail-on gate and --rule overrides up front; a
        # bad rule is a usage error (argparse-style exit 2), not operational.
        try:
            fail_on_rules = parse_fail_on(args.fail_on or [])
            rule_overrides = parse_rule_overrides(args.rule or [])
            modules = parse_modules(args.modules)
        except ValueError as exc:
            parser.error(str(exc))

        if args.imports:
            return _run_imports(args, modules)
        if args.validate:
            return _run_validate(
                args.target, args.verbose, args.config, args.format, fail_on_rules, args.recursive, rule_overrides
            )
        return _run_import_check(args, fail_on_rules)

    # Operational / internal errors are NOT findings: per the suite convention
    # exit 1 is reserved for findings (block), so these exit 2.
    except ImportCheckerError as e:
        print(f"Error: {e}", file=sys.stderr)
        return EXIT_ERROR
    except KeyboardInterrupt:
        print("\nOperation cancelled by user", file=sys.stderr)
        return EXIT_ERROR
    except Exception as e:
        print(f"Unexpected error: {e}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
