#!/usr/bin/env python3
"""Import facts (``--imports``): a read-only export of what Python code imports.

``--check`` already computes, per file, which imports exist and whether each
bound name is referenced -- that is how it finds unused imports. This module
exports those same facts as *data for other tools*, instead of turning them into
findings.

**Facts are not findings.** An import site has no severity: "yaml is imported on
line 3" is not a problem to fix, so forcing it into the shared envelope's
``findings`` array would be a lie (and would let ``--fail-on`` gate CI on it).
``--imports`` therefore emits a SIBLING document type: the same Dependably
envelope identity (``tool`` / ``toolVersion`` / ``schemaVersion`` / ``target`` /
``summary``), with ``findings`` replaced by ``imports`` and an explicit
``documentType`` discriminator so a consumer never has to infer the payload from
whichever key happens to be present.

**Scope.** Python language facts only. This module knows nothing about
distributions, package managers, purls or vulnerabilities: mapping an import
name to the distribution that ships it (``PyYAML`` -> ``yaml``) needs installed
metadata and belongs to the consumer, not here.

**``unanalyzable`` is load-bearing.** A file that could not be read or parsed is
reported with a stable ``code`` and a human ``reason``, never silently skipped -- "nothing imports X" is only
evidence when the search actually ran over every file. A directory scan that
hits an unparseable file still succeeds and reports every other file. The same
goes for whole DIRECTORIES the walk could not list or would not follow: they are
reported with ``kind: "directory"`` rather than quietly dropping everything
inside them.

**Reaching a module without naming it.** ``getattr``/``setattr``/``delattr``,
a ``globals()``/``locals()``/``vars()`` subscript, ``exec``/``eval`` and a
COMPUTED ``import_module``/``__import__`` all reach a module's contents without
an import statement naming them, and the AST sees every one of them. Each file
entry carries them in ``dynamicResolution``, with the HANDLE the shape names
(``getattr(yaml.loader, x)`` -> ``yaml`` + ``loader``) or an explicit
``handle: null`` where none can be attributed -- a consumer reads these per handle,
so a bare "this file does dynamic things" flag would be almost useless, and
"names nothing" is a different fact from "not present". The list is per FILE and
joined by NAME: a record is not an import site, and the handle may have been
bound by a different site of the same file.

**What ``attributes`` does not cover.** It records attribute chains accessed on
the BOUND NAME (``yaml.load``, ``google.genai.Client``). A method called on an
INSTANCE of an imported class -- ``BeautifulSoup(html).find_all(...)``, or the
far commoner ``soup = BeautifulSoup(html)`` then ``soup.find_all(...)`` -- is
deliberately not recorded: knowing ``find_all`` belongs to ``bs4`` needs type
inference, and a facts tool must not guess. So an empty or partial
``attributes`` is opaque, not a negative: it means "no attribute access on the
binding was observed", never "that symbol is unused". The import site itself is
still reported, which is the fact a consumer can rely on.
"""

import ast
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

try:  # flat layout (src/ on sys.path)
    from checker import (
        CODE_SYMLINKED_DIRECTORY,
        CODE_UNLISTABLE_DIRECTORY,
        EXIT_OK,
        FACTS_SUFFIXES,
        TOOL_NAME,
        UnanalyzablePath,
        __version__,
        _cast_type_arg,
        _collect_cast_aliases,
        _forward_ref_names,
        display_path,
        discover_python_files,
        emit_json,
        scoped_import_usage,
    )
except ImportError:  # pragma: no cover - installed wheel layout (src.checker)
    from .checker import (
        CODE_SYMLINKED_DIRECTORY,
        CODE_UNLISTABLE_DIRECTORY,
        EXIT_OK,
        FACTS_SUFFIXES,
        TOOL_NAME,
        UnanalyzablePath,
        __version__,
        _cast_type_arg,
        _collect_cast_aliases,
        _forward_ref_names,
        display_path,
        discover_python_files,
        emit_json,
        scoped_import_usage,
    )

# Discriminates this document from the shared ``findings`` envelope. A document
# without the key is the findings document (schema 1.0 predates the split).
DOCUMENT_TYPE = "imports"

# ``schemaVersion`` of THIS document, versioned independently of the findings
# document's ``checker.SCHEMA_VERSION`` and read together with ``documentType``.
#
# MAJOR.MINOR (readme.md states the rule beside the document spec):
#   MINOR -- the document only grew. Every key released earlier keeps its name,
#            its value and its position, so a consumer written against a lower
#            minor of the same major reads the same facts: note the difference
#            and proceed.
#   MAJOR -- something released was removed, renamed, moved or changed meaning.
#            A consumer written against an older major must refuse the document
#            rather than guess.
#
# 1.1 adds ``code`` to every ``unanalyzable`` entry. It is 1.1 and not 1.0
# because 1.4.0 and 1.5.0 both grew this document while the number stayed put,
# which left the only consumer probing for key presence to tell releases apart
# -- and made the "newer minor, proceed with a note" arm of its own gate
# structurally unreachable. The tool's semver answers a different question:
# ``pycheck`` 1.5.0 says what the TOOL is, ``schemaVersion`` says what the
# DOCUMENT is, and a change to coverage alone (which files are scanned, which
# shapes are recognised) moves the first and not the second.
FACTS_SCHEMA_VERSION = "1.1"

# ``kind`` values: the statement shape an import site came from.
KIND_IMPORT = "import"  # import a.b.c [as x]
KIND_FROM_IMPORT = "from-import"  # from a.b import c [as x]
KIND_DYNAMIC = "dynamic"  # importlib.import_module("a") / __import__("a")

# Callables treated as a dynamic import when handed a literal string.
_DYNAMIC_CALLS = frozenset({"import_module", "__import__"})

# ``dynamicResolution`` kinds: the callable AS THE SOURCE SPELLS IT, so the
# document reports the shape that is there rather than a category invented here.
# Attribute access built from a string (``getattr`` and friends) may be spelled
# as a method call -- ``monkeypatch.setattr(yaml.loader, "Loader", stub)`` is the
# common pytest idiom -- so the receiver is ignored and the HANDLE is read off
# the first argument. The others are matched only as a bare-name call: a
# ``df.eval(...)`` or ``obj.vars()`` is somebody else's method, and reporting it
# would name a handle that has nothing to do with an import.
_ATTRIBUTE_CALLS = frozenset({"getattr", "setattr", "delattr"})
_NAMESPACE_CALLS = frozenset({"globals", "locals", "vars"})
_EVAL_CALLS = frozenset({"exec", "eval"})

# A dynamic-resolution record plus its sort key: (line, column, kind, handle,
# attribute). The column never reaches the document; it only keeps two records
# on one line in source order, on every interpreter.
_OrderedResolution = Tuple[Tuple[int, int, str, str, str], Dict[str, Any]]

# ``kind`` values for an ``unanalyzable`` entry: what the scan could not read.
KIND_FILE = "file"
KIND_DIRECTORY = "directory"

# STABLE codes for an ``unanalyzable`` entry -- the value a consumer branches
# on. The prose ``reason`` beside each one carries the interpreter's own message
# and is free to be reworded; the code is not. They are a CLOSED set, enumerated
# in ``UNANALYZABLE_CODES`` and in the readme, exactly as the findings document
# enumerates its rule ids: degradation handling is the thing most likely to be
# written against this field, and asking a consumer to string-match
# ``reason.startswith("syntax error:")`` makes that handling break on a
# rewording it cannot see coming. The file codes say how far the tool got; the
# two directory codes come from the walk (``checker``) and are re-exported here
# so the whole registry reads in one place.
CODE_UNREADABLE = "unreadable"  # the bytes could not be read (I/O)
CODE_SYNTAX_ERROR = "syntax-error"  # ast.parse rejected it as Python
CODE_PARSE_ERROR = "parse-error"  # ast.parse failed some other way
CODE_ANALYSIS_ERROR = "analysis-error"  # it parsed; extracting the facts failed
CODE_INTERNAL_ERROR = "internal-error"  # a defect here, reported rather than raised

UNANALYZABLE_CODES = (
    CODE_UNREADABLE,
    CODE_SYNTAX_ERROR,
    CODE_PARSE_ERROR,
    CODE_ANALYSIS_ERROR,
    CODE_INTERNAL_ERROR,
    CODE_SYMLINKED_DIRECTORY,
    CODE_UNLISTABLE_DIRECTORY,
)

# A site plus its sort key: (statement line, position within the statement,
# kind, qualified). The key is interpreter-independent -- see collect_file_facts.
_OrderedSite = Tuple[Tuple[int, int, str, str], Dict[str, Any]]

# An import under one of these is reported ``conditional``: real evidence, but
# the shape an OPTIONAL dependency is used with. ``TryStar`` only exists on 3.11+.
_CONDITIONAL_NODES: Tuple[type, ...] = tuple(
    node for node in (ast.If, ast.Try, getattr(ast, "TryStar", None)) if node is not None
)


class _ReferenceCollector(ast.NodeVisitor):
    """Collect per-name usage facts from one module's AST.

    Three sets, deliberately kept apart (a consumer that wants "used at all"
    takes the union; one that wants "the code actually reads it" does not):

    * ``loads`` -- names read anywhere, including inside string forward-reference
      annotations (``def f(x: "Loader")``) and ``typing.cast("Loader", x)``,
      which are invisible to a scanner that masks string literals.
    * ``bare_loads`` -- names read WITHOUT being the base of an attribute chain
      (``register(yaml)``, not ``yaml.load(...)``). A bare read hands the whole
      module object to something else, so it reaches anything in it; the
      attribute chains alone cannot show it, because they record the access and
      not the read. String forward references are deliberately NOT bare reads:
      an annotation names one symbol, it does not pass the module anywhere.
    * ``attributes`` -- the dotted chains accessed on a bound name (``yaml.load``
      -> ``{"yaml": {"load"}}``, ``google.genai.Client`` ->
      ``{"google": {"genai.Client"}}``), which is what answers symbol-level
      questions.
    * ``exported`` -- names listed in ``__all__``; a re-export, NOT a reference.
    """

    def __init__(self, cast_names: Set[str]) -> None:
        self.loads: Set[str] = set()
        self.bare_loads: Set[str] = set()
        self.attributes: Dict[str, Set[str]] = {}
        self.exported: Set[str] = set()
        self._cast_names = cast_names
        # Attribute nodes already covered by a longer chain (see _record_chain).
        self._consumed: Set[int] = set()
        # Name nodes that are the base of a recorded chain, so a read of them is
        # an attribute access rather than a bare read. Filled by _record_chain,
        # which always runs on the outermost Attribute BEFORE the walk descends
        # to the base Name -- parent before child, so the mark is in place.
        self._chain_bases: Set[int] = set()

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load):
            self.loads.add(node.id)
            if id(node) not in self._chain_bases:
                self.bare_loads.add(node.id)
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if id(node) not in self._consumed:
            self._record_chain(node)
        self.generic_visit(node)

    def _record_chain(self, node: ast.Attribute) -> None:
        """Record the whole dotted chain accessed on a bound name.

        ``yaml.load`` -> ``load``, but ``google.genai.Client`` ->
        ``genai.Client`` and ``a.b.c.run`` -> ``b.c.run``. Truncating to the
        first segment answers no symbol-level question for a dotted or namespace
        module: ``genai`` is part of the module path, not a symbol. A consumer
        that matched a distribution to ``qualified`` (``google.genai``) strips
        that prefix and is left with ``Client``.

        Only the maximal chain is kept -- its prefixes are marked consumed, so
        ``google.genai.Client`` does not also record ``genai``. A chain running
        through a call or a subscript (``a.b(x).c``, ``a.b[0].c``) ends there:
        what ``c`` belongs to is a question about a value, not about the import.
        """
        parts: List[str] = []
        chain: List[int] = []
        current: ast.expr = node
        while isinstance(current, ast.Attribute):
            parts.append(current.attr)
            chain.append(id(current))
            current = current.value
        if not isinstance(current, ast.Name) or not isinstance(current.ctx, ast.Load):
            return
        self._consumed.update(chain)
        self._chain_bases.add(id(current))
        self.attributes.setdefault(current.id, set()).add(".".join(reversed(parts)))

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._string_annotation(node.annotation)
        if isinstance(node.target, ast.Name) and node.target.id == "__all__" and node.value is not None:
            self._all_exports(node.value)
        self.generic_visit(node)

    def visit_arg(self, node: ast.arg) -> None:
        if node.annotation is not None:
            self._string_annotation(node.annotation)
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        if node.returns is not None:
            self._string_annotation(node.returns)
        self.generic_visit(node)

    visit_AsyncFunctionDef = visit_FunctionDef  # type: ignore[assignment]

    def visit_Call(self, node: ast.Call) -> None:
        type_arg = _cast_type_arg(node, self._cast_names)
        if type_arg is not None:
            self._string_annotation(type_arg)
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        if any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets):
            self._all_exports(node.value)
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        if isinstance(node.target, ast.Name) and node.target.id == "__all__":
            self._all_exports(node.value)
        self.generic_visit(node)

    def _string_annotation(self, annotation: ast.expr) -> None:
        for sub in ast.walk(annotation):
            if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                self.loads.update(_forward_ref_names(sub.value))

    def _all_exports(self, value: ast.expr) -> None:
        if isinstance(value, (ast.List, ast.Tuple)):
            for elt in value.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    self.exported.add(elt.value)


class _Usage:
    """Name-level facts for one parsed module, plus the scope-resolution index."""

    def __init__(self, tree: ast.AST) -> None:
        collector = _ReferenceCollector(_collect_cast_aliases(tree))
        collector.visit(tree)
        self.loads = collector.loads
        self.bare_loads = collector.bare_loads
        self.attributes = collector.attributes
        self.exported = collector.exported
        try:
            used_keys, protected = scoped_import_usage(tree)
        except Exception:  # pragma: no cover - defensive: never worse than flat
            used_keys, protected = set(), set()
        self.used_keys: Set[Tuple[int, str]] = used_keys
        # ``__all__`` entries land in the scope model's ``protected`` set too.
        # A re-export is a separate fact from a reference, so drop them here.
        self.protected: Set[str] = protected - self.exported

    def referenced(self, name: str, statement_line: int, scope_aware: bool = True) -> bool:
        """Whether ``name``, bound by the import on ``statement_line``, is read.

        The same two-pass analysis ``--check`` uses: a flat "loaded somewhere"
        pass refined by Python's scoping rules, so a name shadowed by a
        parameter in an unrelated scope is not counted as a reference to the
        import. A dynamic import binds through an assignment the scope model
        does not attribute to an import statement, so it stays on the flat pass
        (``scope_aware=False``).
        """
        if name not in self.loads:
            return False
        if not scope_aware:
            return True
        return (statement_line, name) in self.used_keys or name in self.protected

    def bare_use(self, name: str, statement_line: int, scope_aware: bool = True) -> bool:
        """Whether ``name`` is ever read WITHOUT being the base of an attribute chain.

        Always a subset of :meth:`referenced` -- the same scope resolution
        decides whether the read belongs to this import at all, and only then
        does the shape of the read matter. ``register(yaml)`` is a bare read;
        ``yaml.load(x)`` is not; a file doing both reports both facts.
        """
        return name in self.bare_loads and self.referenced(name, statement_line, scope_aware)

    def attributes_of(self, names: List[str]) -> List[str]:
        """Sorted attribute chains accessed on any of ``names``.

        ``yaml.load`` -> ``load``; ``google.genai.Client`` -> ``genai.Client``.
        An attribute reached through a call or subscript is NOT here -- see
        :func:`_ReferenceCollector._record_chain`; absence means "not observed as
        an attribute access on the binding", never "not used".
        """
        found: Set[str] = set()
        for name in names:
            found.update(self.attributes.get(name, set()))
        return sorted(found)


def _alias_line(node: ast.stmt, alias: ast.alias) -> int:
    """The physical line one import name sits on (3.9 has no per-alias lineno)."""
    return getattr(alias, "lineno", None) or node.lineno


def _split_module(dotted: str) -> Tuple[str, str]:
    """``(top-level, first-two-segments)`` for a dotted module path.

    ``qualified`` equals ``module`` when the path has a single segment. A bare
    top-level name is not enough to attribute a NAMESPACE package
    (``google-*``, ``opentelemetry-*``), where many distributions share one
    top-level name, so the two-segment form is reported wherever it exists.
    """
    parts = dotted.split(".")
    if len(parts) == 1:
        return parts[0], parts[0]
    return parts[0], ".".join(parts[:2])


def _site(
    *,
    module: str,
    qualified: str,
    imported: str,
    line: int,
    kind: str,
    relative: bool,
    conditional: bool,
    bindings: List[str],
    reexported: List[str],
    usage: _Usage,
    statement_line: int,
    scope_aware: bool = True,
) -> Dict[str, Any]:
    """Assemble one import-site object (key order is the documented shape).

    ``imported`` and ``bareUse`` are appended after the fields the first
    released shape defined, so an existing consumer sees every key it already
    reads, unchanged and in the same order.
    """
    return {
        "module": module,
        "qualified": qualified,
        "line": line,
        "kind": kind,
        "relative": relative,
        "conditional": conditional,
        "bindings": bindings,
        "referenced": [n for n in bindings if usage.referenced(n, statement_line, scope_aware)],
        "reexported": reexported,
        "attributes": usage.attributes_of(bindings),
        "imported": imported,
        "bareUse": [n for n in bindings if usage.bare_use(n, statement_line, scope_aware)],
    }


def _plain_import_sites(node: ast.Import, conditional: bool, usage: _Usage) -> List["_OrderedSite"]:
    """One site per alias of ``import a.b [as x], c``: each names its own module."""
    sites = []
    for index, alias in enumerate(node.names):
        module, qualified = _split_module(alias.name)
        bound = alias.asname or module
        sites.append(
            (
                (node.lineno, index, KIND_IMPORT, qualified),
                _site(
                    module=module,
                    qualified=qualified,
                    # The module path as this statement spells it: ``import
                    # a.b.c`` imports ``a.b.c`` while binding ``a``, and neither
                    # ``module`` nor the two-segment ``qualified`` keeps the
                    # tail.
                    imported=alias.name,
                    line=_alias_line(node, alias),
                    kind=KIND_IMPORT,
                    relative=False,
                    conditional=conditional,
                    bindings=[bound],
                    # PEP 484 redundant alias: ``import mod as mod`` is a re-export.
                    reexported=_reexported(bound, alias.asname == alias.name, usage),
                    usage=usage,
                    statement_line=node.lineno,
                ),
            )
        )
    return sites


def _from_import_sites(node: ast.ImportFrom, conditional: bool, usage: _Usage) -> List["_OrderedSite"]:
    """One site per imported name of ``from a.b import c, d``.

    Splitting per name is what makes ``qualified`` well defined: with a bare
    source module the second segment can only come from the import side
    (``from google import genai`` -> ``google.genai``), and a statement naming
    two of them has two different qualified forms.
    """
    source = "." * node.level + (node.module or "")
    relative = node.level > 0
    sites = []
    for index, alias in enumerate(node.names):
        module, qualified = (source, source) if relative else _split_module(source)
        if not relative and alias.name != "*" and module == qualified:
            # Bare source: the second segment comes from the import side.
            qualified = f"{source}.{alias.name}"
        bound = alias.asname or alias.name
        sites.append(
            (
                (node.lineno, index, KIND_FROM_IMPORT, qualified),
                _site(
                    module=module,
                    qualified=qualified,
                    # The SOURCE module's own name for what this binds, which
                    # an alias otherwise erases: ``from a.b import c as d``
                    # reports ``c``, and ``qualified`` (``a.b``) cannot carry
                    # it because ``from a import c as d`` has the same shape.
                    imported=alias.name,
                    line=_alias_line(node, alias),
                    kind=KIND_FROM_IMPORT,
                    relative=relative,
                    conditional=conditional,
                    bindings=[bound],
                    # PEP 484 redundant alias: ``from m import X as X`` is a re-export.
                    reexported=_reexported(bound, alias.asname == alias.name, usage),
                    usage=usage,
                    statement_line=node.lineno,
                ),
            )
        )
    return sites


def _reexported(bound: str, redundant_alias: bool, usage: _Usage) -> List[str]:
    """``[bound]`` when the name is re-exported, else ``[]``.

    Two independent declarations of a public re-export: membership in
    ``__all__``, and the PEP 484 redundant alias (``from m import X as X``)
    that ruff/mypy/pyright already honour. Kept out of ``referenced``: they are
    different facts, and a consumer wanting "used at all" unions the two.
    """
    return [bound] if redundant_alias or bound in usage.exported else []


def _called_name(node: ast.Call) -> Tuple[Optional[str], bool]:
    """``(name, via_attribute)`` for ``f(...)`` / ``x.f(...)``; ``(None, False)`` otherwise."""
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr, True
    if isinstance(func, ast.Name):
        return func.id, False
    return None, False


def _dotted_handle(expr: ast.expr) -> Optional[Tuple[str, str]]:
    """``(bound name, dotted remainder)`` for ``yaml`` / ``yaml.loader``, else ``None``.

    The remainder is spelled exactly like an entry in the site's ``attributes``
    (``yaml.loader`` -> ``"loader"``, a bare ``yaml`` -> ``""``), so a consumer
    joins the two facts without needing a second grammar. A first argument that
    is not a plain dotted name -- ``getattr(load(), x)``, ``getattr(self.client,
    x)`` -- names no import handle and is not reported: what it resolves on is a
    question about a value.
    """
    parts: List[str] = []
    current: ast.expr = expr
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if not isinstance(current, ast.Name) or not isinstance(current.ctx, ast.Load):
        return None
    return current.id, ".".join(reversed(parts))


def _dynamic_module(node: ast.Call) -> Optional[str]:
    """The literal module name of ``import_module("a")`` / ``__import__("a")``.

    ``None`` when this is not a dynamic import, or when its argument is not a
    literal string -- there is no module name to report, and inventing one is
    worse than reporting nothing (the file still appears as analyzed).
    """
    called, _ = _called_name(node)
    if called not in _DYNAMIC_CALLS or not node.args:
        return None
    arg = node.args[0]
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return arg.value
    return None


def _dynamic_site(
    node: ast.Call, conditional: bool, usage: _Usage, bound_by: Dict[int, List[str]]
) -> Optional["_OrderedSite"]:
    """One site for a dynamic import; ``bindings`` is empty when nothing is assigned."""
    dotted = _dynamic_module(node)
    if dotted is None:
        return None
    relative = dotted.startswith(".")
    module, qualified = (dotted, dotted) if relative else _split_module(dotted)
    bindings = bound_by.get(id(node), [])
    return (
        (node.lineno, node.col_offset, KIND_DYNAMIC, qualified),
        _site(
            module=module,
            qualified=qualified,
            # The literal argument as written, dotted tail included.
            imported=dotted,
            line=node.lineno,
            kind=KIND_DYNAMIC,
            relative=relative,
            conditional=conditional,
            bindings=bindings,
            reexported=[b for b in bindings if b in usage.exported],
            usage=usage,
            statement_line=node.lineno,
            scope_aware=False,
        ),
    )


def _dynamic_bindings(tree: ast.AST) -> Dict[int, List[str]]:
    """Map each assigned call node to the names the assignment binds to it."""
    bound: Dict[int, List[str]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        value = node.value
        if not isinstance(value, ast.Call):
            continue
        targets = list(node.targets) if isinstance(node, ast.Assign) else [node.target]
        names = [t.id for t in targets if isinstance(t, ast.Name)]
        if names:
            bound.setdefault(id(value), []).extend(names)
    return bound


def _record(
    kind: str, node: ast.expr, handle: Optional[str] = None, attribute: Optional[str] = None
) -> "_OrderedResolution":
    """One dynamic-resolution record plus its sort key (key order is documented)."""
    return (
        (node.lineno, node.col_offset, kind, handle or "", attribute or ""),
        {"kind": kind, "handle": handle, "attribute": attribute, "line": node.lineno},
    )


def _module_bindings(sites: List[Dict[str, Any]]) -> List[Tuple[str, str]]:
    """``(source module path, bound name)`` for every site that binds a MODULE.

    A string target names the module the way the SOURCE does (``"yaml.load"``),
    which is not always the way this file does: ``import yaml as y`` binds
    ``y``, and pytest resolves the string through the import system, not through
    this file's namespace. Matching the string's head against bound names alone
    therefore dropped the spelling that actually resolves and kept the one that
    does not -- ``"y.load"`` was reported, ``"yaml.load"`` was silence, on a file
    that plainly imported the distribution.

    Only ``import`` and ``dynamic`` sites are listed: their binding IS the
    module object the string reaches into, so naming it is a true statement
    about that name. A from-import binds a SYMBOL -- patching ``"yaml.load"``
    does not reach the contents of ``safe_load`` -- so ``from yaml import
    safe_load`` beside ``mp.setattr("yaml.load", stub)`` is still reported
    nowhere. That is a known gap rather than a decision that it reaches
    nothing; see the readme's open list.
    """
    pairs: List[Tuple[str, str]] = []
    for site in sites:
        if site["kind"] not in (KIND_IMPORT, KIND_DYNAMIC):
            continue
        imported = site.get("imported")
        if not imported:
            continue
        for name in site["bindings"]:
            if name != "*":
                pairs.append((imported, name))
    return pairs


def _string_handle(target: str, handles: Set[str], modules: List[Tuple[str, str]]) -> Optional[str]:
    """The bound name a string TARGET reaches (``"yaml.load"`` -> ``yaml``), else ``None``.

    The other spelling of the same idiom: ``monkeypatch.setattr("yaml.load",
    stub)`` reaches into ``yaml`` exactly as ``monkeypatch.setattr(yaml.loader,
    "Loader", stub)`` does, but the handle is inside a literal, so
    ``_dotted_handle`` -- which needs an ``ast.Name`` to bottom out in -- sees
    nothing and the call was reported nowhere. It is a hole rather than a
    boundary: the standing gate is that a handle the file never imported
    implicates no import, and this string names one the file DID import.

    Two spellings can name it. The head may be a name this file BOUND
    (``import yaml`` -> ``"yaml.load"``), or the string may spell the module the
    way the SOURCE does while this file binds it under another name
    (``import yaml as y`` -> ``"yaml.load"``, which is the string pytest
    resolves). Both are answered with the BOUND name, never with the string's
    own head: ``handle`` is joined by NAME against a site's ``bindings``, so a
    handle no site bound would leave the consumer's join matching nothing --
    narrower than naming no handle at all, and silently so. The second form
    matches on the whole dotted PREFIX, not the head, because ``import
    yaml.loader as yl`` binds ``yaml.loader``: ``"yaml.loader.Loader"`` reaches
    ``yl`` and ``"yaml.load"`` does not. When several names bind one module the
    first in source order is reported; they are the same module object, so the
    facts a consumer reaches through either are the same.

    Only the HEAD of the match is returned, and the rest of the string is
    deliberately dropped. Where the path to the object stops and the resolved
    symbol starts is the CALLEE's convention -- pytest's two-argument form puts
    the symbol last (``"yaml.load"``), the three-argument form does not -- and
    this module reports Python facts, not pytest's signature. Reporting the tail
    as ``attribute`` would also publish the resolved symbol under a key that
    means "the dotted remainder the handle was reached through", which is the
    narrowing the document refuses for ``getattr(yaml, "load")``. The handle is
    the fact.

    A target with no dot at all (``"yaml"``) is the degenerate case and is
    reported: it names the whole module, which is the loudest reading of the
    line, and the dotted-NAME form beside it (``getattr(yaml, x)``) has always
    been reported the same way. Refusing it would mean encoding pytest's own
    argument validation, which this module does not do anywhere else.
    """
    head = target.split(".")[0]
    if head in handles:
        return head
    for imported, name in modules:
        if target == imported or target.startswith(imported + "."):
            return name
    return None


def _is_string_expression(expr: ast.expr) -> bool:
    """Whether the AST shows this expression to BE a string, literal or not.

    A closed set of shapes: a literal, an f-string, ``+``/``%`` on one, and
    ``.format()``/``.join()`` called on one. It exists to separate "a string
    target whose value this analysis cannot read" from "an object", because the
    two get opposite treatment -- the first is reported with ``handle: null``,
    the second is not reported at all (what a value resolves on is a question
    about the value). ``monkeypatch.setattr(obj, "attr", value)`` is the reason
    the separation has to be this strict: a first argument that is merely an
    expression is far more often an ordinary object being patched, and reporting
    every one of those would fill the document with records that implicate no
    import.

    The list is open by construction: a string built somewhere else and passed
    in as a name (``target = f"yaml.{x}"`` then ``mp.setattr(target, stub)``) is
    not a shape this can see, and is reported nowhere.
    """
    if isinstance(expr, ast.Constant):
        return isinstance(expr.value, str)
    if isinstance(expr, ast.JoinedStr):
        return True
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, (ast.Add, ast.Mod)):
        return _is_string_expression(expr.left) or _is_string_expression(expr.right)
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute):
        if expr.func.attr in ("format", "join"):
            return _is_string_expression(expr.func.value)
    return False


def _attribute_resolution(
    node: ast.Call,
    called: str,
    via_attribute: bool,
    handles: Set[str],
    modules: List[Tuple[str, str]],
) -> Optional["_OrderedResolution"]:
    """``getattr``/``setattr``/``delattr`` on a handle this file imported.

    The handle comes from the FIRST ARGUMENT, never from the receiver, so the
    method spelling (``monkeypatch.setattr(yaml.loader, "Loader", stub)``) is
    caught and ``getattr(self, name)`` / ``getattr(settings, name)`` are not
    reported at all: a handle the file never imported implicates no import, and
    emitting it would invite a consumer to match it against an unrelated one.

    A first argument written as a STRING (``monkeypatch.setattr("yaml.load",
    stub)``) resolves the same way, but only for the METHOD spelling. The
    builtin takes an object: ``setattr("yaml.load", stub)`` sets an attribute on
    a ``str`` and reaches nothing in ``yaml``, so reporting it would put a
    handle in the document that the line provably does not touch -- a fact this
    module would have invented. A receiver means the callee decides what the
    string denotes, and every library that spells it this way (pytest's
    ``monkeypatch``) reads it as a dotted path to the target.

    A string this analysis cannot READ -- ``mp.setattr(f"yaml.{name}", stub)``,
    ``mp.setattr("ya" + "ml.load", stub)`` -- is reported with ``handle: null``,
    the same answer a computed ``import_module(x)`` gets and for the same
    reason: the shape is present and names nothing this analysis can attribute,
    which is a fact, and reporting it nowhere would let a consumer read an empty
    ``dynamicResolution`` as "this file resolves nothing at runtime". Guessing a
    handle from the literal half of an f-string is the other direction and is
    not taken: half the name is computed, and a caveat narrowed to a partly-read
    name is narrower than the whole-file one that ``null`` asks for.
    """
    if not node.args:
        return None
    handle = _dotted_handle(node.args[0])
    if handle is not None:
        if handle[0] not in handles:
            return None
        return _record(called, node, handle[0], handle[1] or None)
    if not via_attribute:
        return None
    first = node.args[0]
    if isinstance(first, ast.Constant) and isinstance(first.value, str):
        named = _string_handle(first.value, handles, modules)
        return None if named is None else _record(called, node, named)
    if _is_string_expression(first):
        return _record(called, node)
    return None


def _call_resolution(
    node: ast.Call, handles: Set[str], modules: List[Tuple[str, str]]
) -> Optional["_OrderedResolution"]:
    """The dynamic-resolution record for one call, if it is one of the shapes."""
    called, via_attribute = _called_name(node)
    if called is None:
        return None
    if called in _ATTRIBUTE_CALLS:
        return _attribute_resolution(node, called, via_attribute, handles, modules)
    if called in _EVAL_CALLS and not via_attribute:
        # ``exec``/``eval`` run source this analysis never sees; the handles are
        # inside a string, so the record names none.
        return _record(called, node)
    if called in _DYNAMIC_CALLS and node.args and _dynamic_module(node) is None:
        # A literal argument is already a ``dynamic`` SITE with a module name; a
        # computed one has none, and used to be reported nowhere at all.
        return _record(called, node)
    return None


def _namespace_resolution(node: ast.Subscript, handles: Set[str]) -> Optional["_OrderedResolution"]:
    """``globals()["x"]`` / ``vars(yaml)["x"]`` -- a name looked up in a namespace dict.

    Only the subscripted form: a bare ``globals()`` handed to something else is
    a question about a value. No argument means the module's own namespace, so
    the record names no handle; an argument that is not an imported handle is
    somebody else's object and is not reported, exactly as for ``getattr``.
    """
    call = node.value
    if not isinstance(call, ast.Call):
        return None
    called, via_attribute = _called_name(call)
    if called is None or called not in _NAMESPACE_CALLS or via_attribute:
        return None
    if not call.args:
        return _record(called, node)
    handle = _dotted_handle(call.args[0])
    if handle is None or handle[0] not in handles:
        return None
    return _record(called, node, handle[0], handle[1] or None)


def collect_dynamic_resolution(tree: ast.AST, sites: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Every dynamic-resolution record in one parsed module, in source order.

    PER FILE, not per site, for two reasons. A record is not an import site: it
    has no module, and several of the shapes (``globals()[...]``, ``exec``, a
    computed ``import_module``, a string target this analysis cannot read) name
    no handle at all, so attaching them to a
    site would mean either dropping them -- "names nothing" is a fact, and a
    different one from "not present" -- or repeating every one of them on every
    site in the file. And a ``getattr`` names a HANDLE, which may well have been
    bound by a different site of the same file (or by several: two importers of
    one name, an ``as`` alias); attribution is therefore by NAME, which is a
    join the consumer makes against ``bindings``, not a containment the document
    can assert. The file is the smallest scope in which the name is meaningful,
    so it is the scope the list hangs off.

    ``handles`` is every name bound by an import in this file, star imports
    excluded (``*`` binds unknowable names, so it can neither confirm nor deny a
    handle); ``modules`` is the same set seen from the source's side, for a
    string target that spells a module the way it is published rather than the
    way this file aliased it (``_module_bindings``). Records are sorted by
    position, never by dict iteration, so the document is byte-stable.
    """
    handles = {name for site in sites for name in site["bindings"] if name != "*"}
    modules = _module_bindings(sites)
    ordered: List[_OrderedResolution] = []
    for node in ast.walk(tree):
        found: Optional[_OrderedResolution] = None
        if isinstance(node, ast.Subscript):
            found = _namespace_resolution(node, handles)
        elif isinstance(node, ast.Call):
            found = _call_resolution(node, handles, modules)
        if found is not None:
            ordered.append(found)
    ordered.sort(key=lambda pair: pair[0])
    return [record for _, record in ordered]


def _collect_import_nodes(node: ast.AST, conditional: bool, acc: List[Tuple[ast.AST, bool]]) -> None:
    """Depth-first collect of import statements/calls, tracking try/if nesting."""
    if isinstance(node, (ast.Import, ast.ImportFrom, ast.Call)):
        acc.append((node, conditional))
    inner = conditional or isinstance(node, _CONDITIONAL_NODES)
    for child in ast.iter_child_nodes(node):
        _collect_import_nodes(child, inner, acc)


def collect_file_facts(tree: ast.AST) -> List[Dict[str, Any]]:
    """Every import site in one parsed module, in a deterministic order.

    Sites come out in SOURCE order, keyed by the statement's own line and the
    position of the name within that statement -- never by the reported
    ``line``. Both parts are the same on every supported interpreter, whereas
    ``line`` is not: Python 3.9 has no per-alias position info, so every name of
    a multi-line ``from x import (a, b, c)`` reports the statement's opening
    line there. Sorting on that would make the ARRAY ORDER differ between 3.9
    and 3.10+ for the same file, which is not a difference a consumer diffing
    two documents should have to absorb.
    """
    usage = _Usage(tree)
    bound_by = _dynamic_bindings(tree)
    nodes: List[Tuple[ast.AST, bool]] = []
    _collect_import_nodes(tree, False, nodes)

    ordered: List[_OrderedSite] = []
    for node, conditional in nodes:
        if isinstance(node, ast.Import):
            ordered.extend(_plain_import_sites(node, conditional, usage))
        elif isinstance(node, ast.ImportFrom):
            ordered.extend(_from_import_sites(node, conditional, usage))
        elif isinstance(node, ast.Call):
            dynamic = _dynamic_site(node, conditional, usage, bound_by)
            if dynamic is not None:
                ordered.append(dynamic)
    ordered.sort(key=lambda pair: pair[0])
    return [site for _, site in ordered]


def _read_source(file_path: Path) -> str:
    """Read a file as text, UTF-8 with the same latin-1 fallback ``--check`` uses."""
    try:
        with open(file_path, "r", encoding="utf-8", newline="") as handle:
            return handle.read()
    except UnicodeDecodeError:
        with open(file_path, "r", encoding="latin-1", newline="") as handle:
            return handle.read()


def analyze_file(file_path: Path) -> Tuple[Optional[Dict[str, Any]], Optional[UnanalyzablePath]]:
    """``(facts, None)`` for an analyzed file, ``(None, failure)`` for an unanalyzable one.

    ``facts`` is the file's payload minus its path: its ``sites`` and its
    ``dynamicResolution`` records, both of which the caller copies into the
    document under the file entry.

    Three guarded steps, each with its OWN code and reason, because a consumer
    that sees a file in ``unanalyzable`` should be able to tell how far the tool
    got: ``unreadable`` (I/O), ``syntax-error`` / ``parse-error``
    (``ast.parse``), and ``analysis-error`` (the fact extraction itself -- a file
    can parse and still be too deeply nested to walk). The code is the stable
    half of the pair and the reason is the human half; the code is chosen HERE,
    where the failure happens, so nothing downstream has to recover it by
    reading the prose. The extraction is INSIDE the guard on purpose: raising
    past this function would break its own contract, and the caller's last-resort
    handler would have to describe a failure it cannot see.

    The reason never embeds an absolute path or anything else machine-specific:
    the same tree must produce the same document on any machine.
    """
    try:
        # latin-1 decodes any byte string, so a read only fails on I/O.
        source = _read_source(file_path)
    except OSError as exc:
        return None, UnanalyzablePath(CODE_UNREADABLE, f"unreadable: {exc.strerror or type(exc).__name__}")
    try:
        tree = ast.parse(source, filename=str(file_path))
    except SyntaxError as exc:
        where = f" (line {exc.lineno})" if exc.lineno else ""
        return None, UnanalyzablePath(CODE_SYNTAX_ERROR, f"syntax error: {exc.msg}{where}")
    except (ValueError, RecursionError, MemoryError) as exc:
        # e.g. a source string containing null bytes, or pathological nesting.
        return None, UnanalyzablePath(CODE_PARSE_ERROR, f"parse error: {type(exc).__name__}")
    try:
        sites = collect_file_facts(tree)
        return {"sites": sites, "dynamicResolution": collect_dynamic_resolution(tree, sites)}, None
    except (RecursionError, MemoryError) as exc:
        # A parseable file can still be too deep to walk (a 600-branch if/elif
        # chain nests 600 AST levels). Never let that become "imports nothing".
        return None, UnanalyzablePath(CODE_ANALYSIS_ERROR, f"analysis error: {type(exc).__name__}")


def _discover(
    target: Path, recursive: bool, on_skip: Optional[Callable[[Path, UnanalyzablePath], None]] = None
) -> List[Path]:
    """Files to scan: an explicitly named file whatever its suffix, else the tree.

    A directory scan picks up ``FACTS_SUFFIXES`` -- ``.py``/``.pyw`` plus
    ``.pyi`` stubs -- and skips the same hidden and vendored directories
    ``--check`` skips. The stub suffix is READ here and nowhere else: a stub's
    imports are facts like any other module's (a distribution may be referenced
    only from one), while ``--cleanup``'s rewriter must never see the file, so
    the widened set stops at this mode. A file named on the command line is read
    as asked whatever its suffix -- silently skipping it would leave the
    consumer unable to tell that nothing was searched. ``on_skip`` receives
    every directory the walk could not or would not look inside, so the gap
    reaches the document.
    """
    resolved = target.resolve()
    if resolved.is_dir():
        # Annotated: the flat/wheel import shim above is untyped to mypy.
        found: List[Path] = discover_python_files(resolved, recursive, on_skip, FACTS_SUFFIXES)
        return found
    return [resolved]


def collect_imports(target: Path, recursive: bool = True) -> Tuple[List[Dict[str, Any]], List[Dict[str, str]]]:
    """Scan ``target`` and return ``(analyzed files, unanalyzable paths)``.

    Every path the scan reached appears in exactly one of the two lists: an
    analyzed file with zero imports is still listed (with an empty ``sites``),
    because "this file was searched and imports nothing" and "this file was
    never searched" are different facts to the consumer.

    A DIRECTORY the walk could not list, or would not follow (a symlink), lands
    in the second list too, with ``kind: "directory"``. Without it those files
    would vanish from both lists -- the consumer would see no import of what
    they contain and could read that as a negative, which is the one conclusion
    this document exists to prevent.

    Every entry carries a stable ``code`` from ``UNANALYZABLE_CODES`` beside its
    prose ``reason``; both come from where the failure happened, never from
    re-reading the prose here.
    """
    analyzed: List[Dict[str, Any]] = []
    unanalyzable: List[Dict[str, str]] = []

    def entry(path: Path, kind: str, failure: UnanalyzablePath) -> Dict[str, str]:
        # ``code`` is appended after ``reason``: every key released earlier keeps
        # its name, value and position, so an older consumer reads the same
        # document it always did.
        return {
            "file": display_path(path),
            "kind": kind,
            "reason": failure.reason,
            "code": failure.code,
        }

    def skipped(path: Path, failure: UnanalyzablePath) -> None:
        unanalyzable.append(entry(path, KIND_DIRECTORY, failure))

    for file_path in _discover(target, recursive, skipped):
        try:
            facts, failure = analyze_file(file_path)
        except Exception as exc:  # pragma: no cover - defensive: report, never abort
            facts = None
            failure = UnanalyzablePath(CODE_INTERNAL_ERROR, f"error: {type(exc).__name__}")
        if facts is None:
            # A failure always accompanies a missing payload (analyze_file's
            # contract). The fallback is stated rather than asserted: a file in
            # neither list is the one outcome this document must never produce.
            fallback = failure or UnanalyzablePath(CODE_INTERNAL_ERROR, "error: no facts returned")
            unanalyzable.append(entry(file_path, KIND_FILE, fallback))
        else:
            analyzed.append({"file": display_path(file_path), **facts})
    # Skipped directories arrive in walk order; sort so the document does not
    # depend on filesystem iteration order.
    unanalyzable.sort(key=lambda entry: entry["file"])
    return analyzed, unanalyzable


def filter_modules(analyzed: List[Dict[str, Any]], modules: Set[str]) -> List[Dict[str, Any]]:
    """Keep only the sites whose top-level ``module`` is named in ``modules``.

    An emission filter, not an analysis one: every scanned file still appears
    (possibly with no sites), and a kept site's facts are untouched.

    ``dynamicResolution`` is NOT filtered: its records name a binding, not a
    module, and the handle-less ones (``exec``, ``globals()[...]``) name nothing
    a module filter could match -- dropping them would turn a filtered view into
    a quieter one than the facts warrant, which is the direction this document
    exists to avoid. The records a consumer does not care about simply join
    against no binding it kept.
    """
    return [
        {
            "file": entry["file"],
            "sites": [s for s in entry["sites"] if s["module"].split(".")[0] in modules],
            "dynamicResolution": entry["dynamicResolution"],
        }
        for entry in analyzed
    ]


def build_imports_report(
    target: Any,
    analyzed: List[Dict[str, Any]],
    unanalyzable: List[Dict[str, str]],
    exit_code: int,
) -> Dict[str, Any]:
    """Assemble the imports document: the shared envelope with a facts payload.

    The identity fields match the findings envelope exactly (``tool`` /
    ``toolVersion`` / ``schemaVersion`` / ``target`` / ``summary``) so one
    consumer parses both; ``documentType`` says which payload follows, and
    ``schemaVersion`` is THIS document's (``FACTS_SCHEMA_VERSION``) -- the two
    document types version independently, so the pair is read together.
    ``summary.imports`` counts the sites actually emitted (so it always matches
    the document, filtered or not -- ``--modules`` lowers it while leaving
    ``scanned``/``analyzed`` alone) and ``summary.unanalyzable`` counts the
    ``unanalyzable`` entries, files and directories alike: a consumer must be
    able to see that a negative rests on an incomplete search without walking
    the array. ``summary.scanned`` is every path reached, so
    ``scanned == analyzed + unanalyzable`` always holds.
    """
    emitted = sum(len(entry["sites"]) for entry in analyzed)
    return {
        "tool": TOOL_NAME,
        "toolVersion": __version__,
        "schemaVersion": FACTS_SCHEMA_VERSION,
        "documentType": DOCUMENT_TYPE,
        "target": str(target),
        "summary": {
            "scanned": len(analyzed) + len(unanalyzable),
            "analyzed": len(analyzed),
            "unanalyzable": len(unanalyzable),
            "imports": emitted,
            "exitCode": exit_code,
        },
        "imports": analyzed,
        "unanalyzable": unanalyzable,
    }


def run_imports(
    target: Path,
    recursive: bool = True,
    modules: Optional[Set[str]] = None,
    verbose: bool = False,
) -> int:
    """Run ``--imports`` and write one JSON document to stdout.

    This is a report, not a gate: it exits 0 whenever the scan ran, including
    when some files were unanalyzable -- those are reported, not failures.
    """
    if verbose:
        # stdout carries only the document; status goes to stderr.
        print(f"Collecting import facts under: {target}", file=sys.stderr)
    analyzed, unanalyzable = collect_imports(target, recursive)
    if modules:
        analyzed = filter_modules(analyzed, modules)
    if verbose:
        print(f"Analyzed {len(analyzed)} file(s); {len(unanalyzable)} unanalyzable", file=sys.stderr)
    exit_code: int = EXIT_OK
    emit_json(build_imports_report(target, analyzed, unanalyzable, exit_code))
    return exit_code
