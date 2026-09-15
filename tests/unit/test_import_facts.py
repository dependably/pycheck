"""Tests for ``--imports``: the read-only export of Python import facts.

These assert the FACTS, not findings: an import site carries no severity, so the
document is a sibling of the shared findings envelope (``documentType``
discriminates). The ``unanalyzable`` list is treated as load-bearing throughout
-- a consumer may only read "nothing imports X" as a negative when the search
actually ran over every file.
"""

import ast
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

# Add src directory to path for imports
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from checker import (  # noqa: E402
    FACTS_SUFFIXES,
    SCHEMA_VERSION,
    SKIP_SYMLINKED_DIR,
    SKIP_UNLISTABLE_DIR,
    _skip_walk_error,
    discover_python_files,
    main,
    parse_modules,
    setup_argument_parser,
)
from import_facts import (  # noqa: E402
    CODE_ANALYSIS_ERROR,
    CODE_INTERNAL_ERROR,
    CODE_PARSE_ERROR,
    CODE_SYMLINKED_DIRECTORY,
    CODE_SYNTAX_ERROR,
    CODE_UNLISTABLE_DIRECTORY,
    CODE_UNREADABLE,
    DOCUMENT_TYPE,
    FACTS_SCHEMA_VERSION,
    UNANALYZABLE_CODES,
    analyze_file,
    build_imports_report,
    collect_dynamic_resolution,
    collect_file_facts,
    collect_imports,
    filter_modules,
)

requires_per_alias_lineno = pytest.mark.skipif(
    sys.version_info < (3, 10),
    reason="ast.alias only carries its own lineno on 3.10+; 3.9 falls back to the statement line",
)

# chmod 000 does not stop root, and Windows has no mode bits at all.
requires_unprivileged_posix = pytest.mark.skipif(
    os.name != "posix" or os.geteuid() == 0,
    reason="needs POSIX mode bits and a non-root user to make a directory unlistable",
)


def nested_if_source(depth):
    """A file that parses but nests ``depth`` AST levels (a long elif chain)."""
    lines = ["import yaml", "if c0:", "    pass"]
    for i in range(1, depth):
        lines.append("elif c%d:" % i)
        lines.append("    pass")
    return "\n".join(lines) + "\n"


def sites(source):
    """Every import site of a source string, in document order."""
    return collect_file_facts(ast.parse(source))


def one(source):
    """The single import site of a one-import source string."""
    found = sites(source)
    assert len(found) == 1, found
    return found[0]


def resolutions(source):
    """Every dynamic-resolution record of a source string, in document order."""
    tree = ast.parse(source)
    return collect_dynamic_resolution(tree, collect_file_facts(tree))


def other_interpreters():
    """Interpreters on this machine whose version differs from the running one."""
    found = []
    for candidate in ("/usr/bin/python3", "python3.9", "python3.10", "python3.13"):
        path = candidate if os.path.isabs(candidate) else shutil.which(candidate)
        if not path or not os.path.exists(path):
            continue
        probe = subprocess.run(
            [path, "-c", "import sys; print('%d.%d' % sys.version_info[:2])"],
            capture_output=True,
            text=True,
        )
        version = probe.stdout.strip()
        if probe.returncode == 0 and version and version != "%d.%d" % sys.version_info[:2]:
            found.append(path)
    return found


CHECKER = str(Path(__file__).resolve().parents[2] / "src" / "checker.py")


class TestStatementShapes:
    """Plain imports, from-imports, dotted modules and aliases."""

    def test_plain_import(self):
        site = one("import yaml\n")
        assert site["module"] == "yaml"
        assert site["qualified"] == "yaml"
        assert site["kind"] == "import"
        assert site["line"] == 1
        assert site["bindings"] == ["yaml"]
        assert site["relative"] is False
        assert site["conditional"] is False

    def test_dotted_import_binds_the_top_level_name(self):
        site = one("import a.b.c\n")
        assert site["module"] == "a"
        # First two segments: a bare top-level name cannot attribute a
        # namespace package.
        assert site["qualified"] == "a.b"
        assert site["bindings"] == ["a"]

    def test_aliased_import_binds_the_alias(self):
        site = one("import numpy as np\nprint(np.array)\n")
        assert site["module"] == "numpy"
        assert site["bindings"] == ["np"]
        assert site["referenced"] == ["np"]
        assert site["attributes"] == ["array"]

    def test_from_import(self):
        site = one("from a.b import c\n")
        assert site["module"] == "a"
        assert site["qualified"] == "a.b"
        assert site["kind"] == "from-import"
        assert site["bindings"] == ["c"]

    def test_from_import_alias(self):
        site = one("from yaml import safe_load as load\nload(1)\n")
        assert site["bindings"] == ["load"]
        assert site["referenced"] == ["load"]

    def test_one_site_per_name(self):
        found = sites("import os, sys\nfrom yaml import safe_load, dump\n")
        assert [s["module"] for s in found] == ["os", "sys", "yaml", "yaml"]
        # Source order, including within a statement -- not alphabetical, and
        # not dependent on `line` (which 3.9 reports differently).
        assert [s["bindings"] for s in found] == [["os"], ["sys"], ["safe_load"], ["dump"]]

    def test_star_import_binds_an_unknowable_name(self):
        site = one("from yaml import *\n")
        assert site["module"] == "yaml"
        assert site["qualified"] == "yaml"
        assert site["bindings"] == ["*"]
        assert site["referenced"] == []

    def test_future_import_is_reported_not_skipped(self):
        # --check skips __future__ (it can never be "unused"); the facts export
        # reports every import and lets the consumer filter.
        site = one("from __future__ import annotations\n")
        assert site["module"] == "__future__"
        assert site["bindings"] == ["annotations"]

    @requires_per_alias_lineno
    def test_multiline_from_import_reports_each_names_own_line(self):
        found = sites("from pkg import (\n    a,\n    b,\n)\n")
        assert {s["bindings"][0]: s["line"] for s in found} == {"a": 2, "b": 3}


class TestNamespacePackages:
    """``qualified`` is what lets a consumer attribute a shared top-level name."""

    def test_from_bare_source_builds_the_second_segment_from_the_import_side(self):
        site = one("from google import genai\n")
        assert site["module"] == "google"
        assert site["qualified"] == "google.genai"

    def test_dotted_source_keeps_its_first_two_segments(self):
        site = one("from opentelemetry.sdk import trace\n")
        assert site["module"] == "opentelemetry"
        assert site["qualified"] == "opentelemetry.sdk"

    def test_dotted_namespace_import(self):
        site = one("import google.genai\n")
        assert site["module"] == "google"
        assert site["qualified"] == "google.genai"


class TestRelativeImports:
    """Reported and marked; the consumer filters, the tool does not decide."""

    def test_bare_relative_import(self):
        site = one("from . import sibling\n")
        assert site["relative"] is True
        assert site["module"] == "."
        assert site["bindings"] == ["sibling"]

    def test_dotted_relative_import_keeps_its_leading_dots(self):
        site = one("from ..pkg.sub import thing\n")
        assert site["relative"] is True
        assert site["module"] == "..pkg.sub"
        assert site["qualified"] == "..pkg.sub"


class TestReferencesAndReexports:
    """``referenced`` and ``reexported`` are different facts, kept apart."""

    def test_unreferenced_import(self):
        site = one("import os\n")
        assert site["referenced"] == []
        assert site["reexported"] == []

    def test_referenced_import(self):
        site = one("import os\nprint(os)\n")
        assert site["referenced"] == ["os"]

    def test_all_reexport_is_not_a_reference(self):
        site = one('from yaml import Loader\n__all__ = ["Loader"]\n')
        assert site["reexported"] == ["Loader"]
        assert site["referenced"] == []  # a consumer wanting "used at all" unions the two

    def test_pep484_redundant_alias_is_a_reexport(self):
        site = one("from yaml import Loader as Loader\n")
        assert site["reexported"] == ["Loader"]
        assert site["referenced"] == []

    def test_redundant_module_alias_is_a_reexport(self):
        site = one("import yaml as yaml\n")
        assert site["reexported"] == ["yaml"]

    def test_string_forward_ref_annotation_counts_as_a_reference(self):
        site = one('from yaml import Loader\ndef f(x: "Loader") -> None:\n    pass\n')
        assert site["referenced"] == ["Loader"]

    def test_string_return_annotation_counts_as_a_reference(self):
        site = one('from yaml import Loader\ndef f() -> "Loader":\n    pass\n')
        assert site["referenced"] == ["Loader"]

    def test_typing_cast_string_counts_as_a_reference(self):
        source = 'from typing import cast\nfrom yaml import Loader\ndef f(x):\n    return cast("Loader", x)\n'
        loader = [s for s in sites(source) if s["module"] == "yaml"][0]
        assert loader["referenced"] == ["Loader"]

    def test_annotated_all_assignment_is_a_reexport(self):
        site = one('from yaml import Loader\n__all__: list = ["Loader"]\n')
        assert site["reexported"] == ["Loader"]

    def test_augmented_all_assignment_is_a_reexport(self):
        site = one('from yaml import Loader\n__all__ = []\n__all__ += ["Loader"]\n')
        assert site["reexported"] == ["Loader"]

    def test_string_variable_annotation_counts_as_a_reference(self):
        site = one('from yaml import Loader\nloader: "Loader" = None\n')
        assert site["referenced"] == ["Loader"]

    def test_a_shadowing_parameter_is_not_a_reference_to_the_import(self):
        source = "import json\ndef f(json):\n    return json\n"
        assert one(source)["referenced"] == []


class TestAttributes:
    """Attribute access on the bound name: the symbol-level fact ``--check`` drops."""

    def test_module_handle_attributes(self):
        site = one("import yaml\nyaml.load(yaml.safe_load)\n")
        assert site["attributes"] == ["load", "safe_load"]

    def test_attributes_are_sorted_and_deduplicated(self):
        site = one("import yaml\nyaml.load(1)\nyaml.load(2)\nyaml.dump(3)\n")
        assert site["attributes"] == ["dump", "load"]

    def test_no_attribute_access(self):
        assert one("import yaml\nprint(yaml)\n")["attributes"] == []

    def test_dotted_module_keeps_the_whole_chain(self):
        # ["b"] would answer nothing: `b` is module path, not a symbol.
        site = one("import a.b.c\na.b.c.run()\n")
        assert site["attributes"] == ["b.c.run"]

    def test_namespace_package_keeps_the_symbol(self):
        site = one("import google.genai\ngoogle.genai.Client()\n")
        assert site["attributes"] == ["genai.Client"]
        # A consumer that matched the distribution to `qualified` strips it.
        assert site["qualified"] == "google.genai"

    def test_three_deep_chain_on_a_single_segment_module(self):
        site = one("import yaml\nyaml.parser.ParserError.args\n")
        assert site["attributes"] == ["parser.ParserError.args"]

    def test_only_the_maximal_chain_is_recorded(self):
        # `genai` is a prefix of `genai.Client`, not a second symbol.
        site = one("import google.genai\ngoogle.genai.Client()\ngoogle.genai.types\n")
        assert site["attributes"] == ["genai.Client", "genai.types"]

    def test_a_chain_broken_by_a_call_ends_there(self):
        site = one("import yaml\nyaml.loader(1).result\n")
        assert site["attributes"] == ["loader"]

    def test_a_chain_broken_by_a_subscript_ends_there(self):
        site = one("import yaml\nyaml.loaders[0].result\n")
        assert site["attributes"] == ["loaders"]

    def test_a_method_called_on_an_instance_is_not_recorded(self):
        # Deliberate, documented limitation: knowing `find_all` belongs to bs4
        # needs type inference, which a facts tool must not guess at. Absence
        # from `attributes` is opaque -- never evidence the symbol is unused.
        site = one('from bs4 import BeautifulSoup\nBeautifulSoup("x").find_all("a")\n')
        assert site["attributes"] == []
        # The import site itself is still reported, and still referenced.
        assert site["referenced"] == ["BeautifulSoup"]

    def test_a_method_called_on_an_assigned_instance_is_not_recorded(self):
        source = 'from bs4 import BeautifulSoup\nsoup = BeautifulSoup("x")\nsoup.find_all("a")\n'
        site = one(source)
        assert site["attributes"] == []
        assert site["referenced"] == ["BeautifulSoup"]


class TestConditionalImports:
    """Real evidence, but the shape an OPTIONAL dependency is used with."""

    def test_import_in_try_is_conditional(self):
        site = one("try:\n    import ujson\nexcept ImportError:\n    pass\n")
        assert site["conditional"] is True

    def test_import_in_if_is_conditional(self):
        found = sites("import sys\nif sys.version_info >= (3, 11):\n    import tomllib\n")
        by_module = {s["module"]: s for s in found}
        assert by_module["tomllib"]["conditional"] is True
        assert by_module["sys"]["conditional"] is False

    def test_top_level_import_is_not_conditional(self):
        assert one("import ujson\n")["conditional"] is False

    def test_import_in_a_function_is_not_conditional(self):
        site = one("def f():\n    import ujson\n    return ujson\n")
        assert site["conditional"] is False
        assert site["referenced"] == ["ujson"]


class TestDynamicImports:
    """``importlib.import_module("x")`` / ``__import__("x")`` with a literal."""

    def test_import_module_assigned_to_a_name(self):
        found = sites('import importlib\nmod = importlib.import_module("acme.plugin")\nmod.run()\n')
        dynamic = [s for s in found if s["kind"] == "dynamic"][0]
        assert dynamic["module"] == "acme"
        assert dynamic["qualified"] == "acme.plugin"
        assert dynamic["bindings"] == ["mod"]
        assert dynamic["referenced"] == ["mod"]
        assert dynamic["attributes"] == ["run"]

    def test_unassigned_dynamic_import_binds_nothing(self):
        found = sites('import importlib\nimportlib.import_module("acme")\n')
        dynamic = [s for s in found if s["kind"] == "dynamic"][0]
        assert dynamic["bindings"] == []
        assert dynamic["referenced"] == []

    def test_dunder_import(self):
        dynamic = [s for s in sites('__import__("yaml")\n') if s["kind"] == "dynamic"][0]
        assert dynamic["module"] == "yaml"

    def test_bare_import_module_call(self):
        source = 'from importlib import import_module\nmod = import_module("acme.plugin")\n'
        dynamic = [s for s in sites(source) if s["kind"] == "dynamic"][0]
        assert dynamic["module"] == "acme"

    def test_non_literal_argument_is_not_reported(self):
        # There is no module name to report and inventing one would be worse;
        # the file is still analyzed, so the consumer is not misled.
        assert [s for s in sites("import importlib\nimportlib.import_module(name)\n") if s["kind"] == "dynamic"] == []

    def test_relative_dynamic_import_is_marked(self):
        dynamic = [s for s in sites('__import__(".sub")\n') if s["kind"] == "dynamic"][0]
        assert dynamic["relative"] is True

    def test_a_call_that_is_not_a_plain_name_or_attribute_is_not_a_dynamic_import(self):
        assert [s for s in sites('factory()("yaml")\n') if s["kind"] == "dynamic"] == []


class TestImportedName:
    """``imported``: the name the SOURCE module gives what the site binds."""

    def test_aliased_dotted_from_import_keeps_the_original_name(self):
        # The case the field exists for: `qualified` is the module (`a.b`) and
        # `bindings` is the alias (`d`), so without this the module's own name
        # for the symbol -- `c` -- is in neither, and a consumer asking "is
        # a.b.c referenced?" has to re-read the source to find out.
        site = one("from a.b import c as d\nd()\n")
        assert site["qualified"] == "a.b"
        assert site["bindings"] == ["d"]
        assert site["imported"] == "c"

    def test_aliased_bare_from_import_keeps_the_original_name(self):
        # Same shape one segment shorter -- which is exactly why `qualified`
        # cannot carry the answer: `from a import c as d` reports `a.c`.
        site = one("from a import c as d\nd()\n")
        assert site["qualified"] == "a.c"
        assert site["imported"] == "c"

    def test_unaliased_from_import_reports_the_same_name_it_binds(self):
        site = one("from yaml import safe_load\n")
        assert site["imported"] == "safe_load"
        assert site["bindings"] == ["safe_load"]

    def test_star_import(self):
        assert one("from yaml import *\n")["imported"] == "*"

    def test_relative_from_import(self):
        site = one("from . import sibling\n")
        assert site["module"] == "."
        assert site["imported"] == "sibling"

    def test_plain_import_reports_the_whole_dotted_path(self):
        # `import a.b.c` binds `a` and `qualified` stops at `a.b`, so the tail
        # was unrecoverable too.
        site = one("import a.b.c\n")
        assert site["imported"] == "a.b.c"
        assert site["bindings"] == ["a"]

    def test_aliased_plain_import(self):
        site = one("import numpy as np\nnp.array(1)\n")
        assert site["imported"] == "numpy"
        assert site["bindings"] == ["np"]

    def test_dynamic_import_reports_the_literal(self):
        found = sites('import importlib\nmod = importlib.import_module("acme.plugin")\n')
        dynamic = [s for s in found if s["kind"] == "dynamic"][0]
        assert dynamic["imported"] == "acme.plugin"


class TestBareUse:
    """``bareUse``: read WITHOUT being the base of an attribute chain."""

    def test_a_bare_read_is_reported(self):
        site = one("import yaml\nregister(yaml)\n")
        assert site["bareUse"] == ["yaml"]
        assert site["attributes"] == []

    def test_an_attribute_access_alone_is_not_a_bare_read(self):
        site = one("import yaml\nyaml.safe_load(x)\n")
        assert site["referenced"] == ["yaml"]
        assert site["attributes"] == ["safe_load"]
        assert site["bareUse"] == []

    def test_both_shapes_on_one_binding_report_both_facts(self):
        # The case that was unrecoverable: `attributes` is non-empty, so a
        # consumer reading it alone cannot tell the module was ALSO handed
        # somewhere whole.
        site = one("import yaml\nyaml.safe_load(x)\nregister(yaml)\n")
        assert site["attributes"] == ["safe_load"]
        assert site["bareUse"] == ["yaml"]

    def test_a_dotted_chain_does_not_make_its_prefix_bare(self):
        site = one("import google.genai\ngoogle.genai.Client()\n")
        assert site["attributes"] == ["genai.Client"]
        assert site["bareUse"] == []

    def test_an_attribute_store_is_not_a_bare_read(self):
        site = one("import yaml\nyaml.Loader = None\n")
        assert site["bareUse"] == []

    def test_calling_the_binding_is_a_bare_read(self):
        # A call reads the object before calling it, and for a from-imported
        # symbol that read IS the use.
        site = one("from yaml import safe_load\nsafe_load(x)\n")
        assert site["bareUse"] == ["safe_load"]

    def test_an_unreferenced_import_has_no_bare_use(self):
        site = one("import yaml\n")
        assert site["referenced"] == []
        assert site["bareUse"] == []

    def test_bare_use_is_a_subset_of_referenced(self):
        # A parameter shadowing the name in an unrelated function is not a
        # reference to the import, so it is not a bare use of it either.
        site = one("import yaml\n\n\ndef f(yaml):\n    return yaml\n")
        assert site["referenced"] == []
        assert site["bareUse"] == []

    def test_a_string_forward_reference_is_not_a_bare_read(self):
        # It names one symbol; it hands the module nowhere.
        site = one('from yaml import Loader\n\n\ndef f(x: "Loader") -> None:\n    pass\n')
        assert site["referenced"] == ["Loader"]
        assert site["bareUse"] == []

    def test_an_alias_is_reported_under_the_bound_name(self):
        site = one("import numpy as np\nregister(np)\n")
        assert site["bareUse"] == ["np"]

    def test_a_dynamic_import_binding_can_be_bare(self):
        found = sites('import importlib\nmod = importlib.import_module("acme")\nregister(mod)\n')
        dynamic = [s for s in found if s["kind"] == "dynamic"][0]
        assert dynamic["bareUse"] == ["mod"]

    def test_a_star_import_has_no_bare_use(self):
        assert one("from yaml import *\n")["bareUse"] == []


class TestDynamicResolution:
    """``dynamicResolution``: reaching a module's contents without naming them.

    Per FILE, because a record is not an import site: it names a HANDLE (which
    another site may have bound), and several shapes name nothing at all.
    """

    def test_getattr_on_an_imported_handle(self):
        found = resolutions("import yaml\ngetattr(yaml, name)\n")
        assert found == [{"kind": "getattr", "handle": "yaml", "attribute": None, "line": 2}]

    def test_getattr_on_a_dotted_handle_keeps_the_chain(self):
        found = resolutions("import yaml\ngetattr(yaml.loader, name)\n")
        assert found == [{"kind": "getattr", "handle": "yaml", "attribute": "loader", "line": 2}]

    def test_the_method_call_spelling_reads_the_handle_off_the_first_argument(self):
        # The pytest idiom: the receiver is a fixture, not an import, and the
        # handle being resolved is the first argument.
        source = "import yaml\n\n\ndef test_x(monkeypatch):\n" '    monkeypatch.setattr(yaml.loader, "Loader", stub)\n'
        assert resolutions(source) == [{"kind": "setattr", "handle": "yaml", "attribute": "loader", "line": 5}]

    def test_delattr(self):
        found = resolutions("import yaml\ndelattr(yaml, name)\n")
        assert [r["kind"] for r in found] == ["delattr"]

    def test_a_handle_bound_by_a_different_site_is_still_attributed(self):
        # Attribution is BY NAME: the getattr is nowhere near the import that
        # bound it, and two imports in one file must not be conflated.
        source = "import yaml\nimport requests\n\n\ndef f(name):\n    return getattr(requests, name)\n"
        assert resolutions(source) == [{"kind": "getattr", "handle": "requests", "attribute": None, "line": 6}]

    def test_an_alias_is_reported_under_the_bound_name(self):
        found = resolutions("import numpy as np\ngetattr(np, name)\n")
        assert found[0]["handle"] == "np"

    def test_a_from_imported_symbol_is_a_handle(self):
        found = resolutions("from yaml import loader\ngetattr(loader, name)\n")
        assert found[0]["handle"] == "loader"

    def test_a_dynamic_import_binding_is_a_handle(self):
        source = 'import importlib\nmod = importlib.import_module("yaml")\ngetattr(mod, name)\n'
        assert [r["handle"] for r in resolutions(source)] == ["mod"]

    def test_self_is_not_an_imported_handle(self):
        assert resolutions("import yaml\n\n\ndef f(self, name):\n    return getattr(self, name)\n") == []

    def test_a_local_receiver_is_not_an_imported_handle(self):
        # `settings` is a parameter, not an import: reporting it would invite a
        # consumer to implicate a distribution that has nothing to do with it.
        assert resolutions("import yaml\n\n\ndef f(settings, name):\n    return getattr(settings, name)\n") == []

    def test_a_first_argument_that_is_not_a_dotted_name_is_not_reported(self):
        assert resolutions("import yaml\ngetattr(load(), name)\n") == []
        assert resolutions("import yaml\ngetattr(items[0], name)\n") == []

    def test_a_string_target_names_the_handle_the_file_imported(self):
        # The other spelling of the caught idiom: the handle is inside a
        # literal, so the dotted-name reader saw nothing and the call was
        # reported nowhere at all.
        source = 'import yaml\n\n\ndef test_x(monkeypatch):\n    monkeypatch.setattr("yaml.load", stub)\n'
        assert resolutions(source) == [{"kind": "setattr", "handle": "yaml", "attribute": None, "line": 5}]

    def test_a_string_target_reports_no_attribute(self):
        # Where the path to the object stops and the resolved symbol starts is
        # the callee's convention, not a Python fact, so the tail is not split:
        # the handle is the fact, and a narrowed `attribute` would publish the
        # resolved symbol the document deliberately withholds elsewhere.
        source = 'import yaml\n\n\ndef test_x(monkeypatch):\n    monkeypatch.setattr("yaml.loader.Loader", stub)\n'
        assert resolutions(source)[0]["attribute"] is None

    def test_a_string_target_on_a_from_imported_name(self):
        source = 'from yaml import loader\n\n\ndef test_x(mp):\n    mp.delattr("loader.Loader")\n'
        assert resolutions(source) == [{"kind": "delattr", "handle": "loader", "attribute": None, "line": 5}]

    def test_a_string_target_the_file_never_imported_is_not_reported(self):
        # The standing gate, unchanged: a handle no import bound implicates no
        # import, whichever way the argument is spelled. Neither spelling of the
        # head -- a bound name, nor a module some site imported -- matches here.
        source = 'import yaml\n\n\ndef test_x(monkeypatch):\n    monkeypatch.setattr("requests.get", stub)\n'
        assert resolutions(source) == []
        assert resolutions('import yaml\n\n\ndef t(mp):\n    mp.setattr("os.path.join", stub)\n') == []
        assert resolutions('import yaml as y\n\n\ndef t(mp):\n    mp.setattr("requests.get", stub)\n') == []

    def test_the_builtin_spelling_with_a_string_is_not_reported(self):
        # setattr("yaml.load", stub) sets an attribute on a str and reaches
        # nothing in yaml; reporting it would invent a fact about the line.
        assert resolutions('import yaml\nsetattr("yaml.load", stub)\n') == []
        assert resolutions('import yaml\ngetattr("yaml.load", name)\n') == []

    def test_an_empty_string_target_is_not_reported(self):
        # There is no head to match, so the gate answers the same way it does
        # for a name no import bound. (This case and the one above it used to
        # share a test named for neither of them: it claimed to cover "not a
        # dotted name" while its second case, "os.path.join", is dotted -- and
        # was a duplicate of the gate test, so the no-dot behaviour below went
        # unpinned entirely.)
        assert resolutions('import yaml\n\n\ndef t(mp):\n    mp.setattr("", stub)\n') == []

    def test_a_string_target_with_no_dot_names_the_whole_module(self):
        # The degenerate case IS reported, though every doc sentence frames the
        # feature as a dotted path. It names the module and nothing narrower,
        # which is the loudest reading of the line, and the dotted-NAME form
        # beside it (`getattr(yaml, x)`) has always been reported this way.
        # Refusing it would mean encoding the callee's own argument validation
        # -- pytest rejects a dotless target -- which this module does nowhere.
        source = 'import yaml\n\n\ndef t(mp):\n    mp.setattr("yaml", stub)\n'
        assert resolutions(source) == [{"kind": "setattr", "handle": "yaml", "attribute": None, "line": 5}]

    def test_a_string_target_spelling_the_source_module_resolves_under_the_alias(self):
        # `import yaml as y` binds `y`, but the string names the module the way
        # the import system does -- and "yaml.load" is the string pytest really
        # resolves. Matching the head against bound names alone dropped exactly
        # the resolvable spelling and kept the unresolvable one, withholding a
        # record about a distribution the file plainly imported.
        source = 'import yaml as y\n\n\ndef t(mp):\n    mp.setattr("yaml.load", stub)\n'
        assert resolutions(source) == [{"kind": "setattr", "handle": "y", "attribute": None, "line": 5}]

    def test_a_string_target_spelling_the_local_alias_still_resolves(self):
        # Both spellings answer, and both answer with the BOUND name.
        source = 'import yaml as y\n\n\ndef t(mp):\n    mp.setattr("y.load", stub)\n'
        assert resolutions(source) == [{"kind": "setattr", "handle": "y", "attribute": None, "line": 5}]

    def test_a_string_target_names_a_bound_name_never_the_strings_head(self):
        # `handle` is joined by NAME against a site's `bindings`. Reporting the
        # string's own head ("yaml") would leave that join matching nothing --
        # narrower than naming no handle at all, and silently so.
        source = 'import yaml as y\n\n\ndef t(mp):\n    mp.setattr("yaml.load", stub)\n'
        handle = resolutions(source)[0]["handle"]
        assert handle in one(source)["bindings"]

    def test_a_dotted_alias_is_matched_on_the_whole_prefix(self):
        # `import yaml.loader as yl` binds `yaml.loader`, so "yaml.loader.X"
        # reaches `yl` and "yaml.load" does not: the second names the parent
        # package, whose contents are not what `yl` is. Reporting `yl` for it
        # would be a claim about a binding the line does not touch.
        reached = 'import yaml.loader as yl\n\n\ndef t(mp):\n    mp.setattr("yaml.loader.Loader", stub)\n'
        assert resolutions(reached) == [{"kind": "setattr", "handle": "yl", "attribute": None, "line": 5}]
        parent = 'import yaml.loader as yl\n\n\ndef t(mp):\n    mp.setattr("yaml.load", stub)\n'
        assert resolutions(parent) == []

    def test_a_from_imported_symbol_is_not_a_module_the_string_can_name(self):
        # A from-import binds a SYMBOL: patching "yaml.load" does not reach the
        # contents of `safe_load`, so there is no true statement to make about
        # that binding. A known gap, named in the readme's open list -- not a
        # finding that the line reaches nothing.
        source = 'from yaml import safe_load\n\n\ndef t(mp):\n    mp.setattr("yaml.load", stub)\n'
        assert resolutions(source) == []

    def test_a_module_bound_twice_is_named_by_the_first_binding(self):
        # Both names are the same module object, so a consumer joining per
        # handle reaches the same facts through either; source order makes the
        # choice deterministic rather than dict-order.
        source = 'import yaml as y\nimport yaml as z\n\n\ndef t(mp):\n    mp.setattr("yaml.load", stub)\n'
        assert resolutions(source)[0]["handle"] == "y"

    def test_a_dynamic_import_binding_can_be_named_by_a_string(self):
        source = (
            'import importlib\nmod = importlib.import_module("yaml")\n\n\n'
            'def t(mp):\n    mp.setattr("yaml.load", stub)\n'
        )
        assert [r["handle"] for r in resolutions(source) if r["kind"] == "setattr"] == ["mod"]

    def test_a_string_target_this_analysis_cannot_read_names_no_handle(self):
        # The same answer a computed `import_module(x)` gets, for the same
        # reason: the shape is present and names nothing this analysis can
        # attribute. Reporting it nowhere would let a consumer read an empty
        # `dynamicResolution` as "this file resolves nothing at runtime", which
        # is the hole the literal form was added to close.
        unreadable = [
            'def t(mp, name):\n    mp.setattr(f"yaml.{name}", stub)\n',
            'def t(mp):\n    mp.setattr("ya" + "ml.load", stub)\n',
            'def t(mp, name):\n    mp.setattr("yaml.%s" % name, stub)\n',
            'def t(mp, name):\n    mp.setattr("yaml.{}".format(name), stub)\n',
        ]
        for body in unreadable:
            found = resolutions("import yaml\n\n\n" + body)
            assert found == [{"kind": "setattr", "handle": None, "attribute": None, "line": 5}], body

    def test_the_literal_half_of_an_f_string_is_not_guessed_into_a_handle(self):
        # Half the name is computed. A caveat narrowed to a partly-read name is
        # narrower than the whole-file one `null` asks for, and widening from
        # `null` to a handle later is the safe direction; guessing now is not.
        source = 'import yaml\n\n\ndef t(mp, name):\n    mp.setattr(f"yaml.{name}", stub)\n'
        assert resolutions(source)[0]["handle"] is None

    def test_a_first_argument_that_is_not_a_string_is_still_not_reported(self):
        # `mp.setattr(obj, "attr", value)` is the far commoner shape, and what
        # it resolves on is a question about a value. Reporting every expression
        # as an unreadable target would fill the document with records that
        # implicate no import.
        assert resolutions('import yaml\n\n\ndef t(mp, obj):\n    mp.setattr(obj, "attr", stub)\n') == []
        assert resolutions("import yaml\n\n\ndef t(mp):\n    mp.setattr(load(), stub)\n") == []

    def test_a_string_target_built_elsewhere_is_a_known_gap(self):
        # The list of readable string shapes is OPEN: a string bound to a name
        # first is not a shape the AST shows to be a string at the call site.
        source = 'import yaml\n\n\ndef t(mp, name):\n    target = f"yaml.{name}"\n    mp.setattr(target, stub)\n'
        assert resolutions(source) == []

    def test_the_builtin_spelling_with_an_unreadable_string_is_not_reported(self):
        # Same reason as the literal builtin form: the argument is an object,
        # and a str reaches nothing in yaml however it was built.
        assert resolutions('import yaml\n\n\ndef t(name):\n    getattr(f"yaml.{name}", name)\n') == []

    def test_a_string_target_does_not_make_the_binding_referenced(self):
        # No Name node reads the module, so `referenced` and `bareUse` are
        # unmoved: the record is the fact, and it is joined by NAME.
        source = 'import yaml\n\n\ndef test_x(monkeypatch):\n    monkeypatch.setattr("yaml.load", stub)\n'
        site = one(source)
        assert site["referenced"] == [] and site["bareUse"] == []
        assert resolutions(source)[0]["handle"] == "yaml"

    def test_both_spellings_in_one_file_are_reported_in_source_order(self):
        source = (
            "import yaml\n\n\ndef test_x(monkeypatch):\n"
            '    monkeypatch.setattr("yaml.load", stub)\n'
            '    monkeypatch.setattr(yaml.loader, "Loader", stub)\n'
        )
        assert [(r["line"], r["attribute"]) for r in resolutions(source)] == [(5, None), (6, "loader")]

    def test_getattr_with_no_arguments_is_not_reported(self):
        assert resolutions("import yaml\ngetattr()\n") == []

    def test_a_star_import_cannot_confirm_a_handle(self):
        # `*` binds unknowable names, so it can neither confirm nor deny that
        # `anything` came from yaml.
        assert resolutions("from yaml import *\ngetattr(anything, name)\n") == []

    def test_globals_subscript_names_no_handle(self):
        found = resolutions('import yaml\nglobals()["yaml"].load(x)\n')
        assert found == [{"kind": "globals", "handle": None, "attribute": None, "line": 2}]

    def test_locals_subscript_including_a_store(self):
        assert [r["kind"] for r in resolutions('import yaml\nlocals()["x"] = yaml\n')] == ["locals"]

    def test_vars_with_an_imported_argument_names_the_handle(self):
        found = resolutions('import yaml\nvars(yaml)["safe_load"](x)\n')
        assert found == [{"kind": "vars", "handle": "yaml", "attribute": None, "line": 2}]

    def test_vars_of_a_local_is_not_reported(self):
        assert resolutions('import yaml\n\n\ndef f(settings):\n    return vars(settings)["x"]\n') == []

    def test_an_unsubscripted_namespace_call_is_not_reported(self):
        # What a bare `globals()` is handed to is a question about a value.
        assert resolutions("import yaml\nsend(globals())\n") == []

    def test_a_method_named_vars_is_not_a_namespace_lookup(self):
        assert resolutions('import yaml\nobj.vars()["x"]\n') == []

    def test_exec_and_eval_name_nothing(self):
        found = resolutions('import yaml\nexec("x = 1")\neval(expr)\n')
        assert found == [
            {"kind": "exec", "handle": None, "attribute": None, "line": 2},
            {"kind": "eval", "handle": None, "attribute": None, "line": 3},
        ]

    def test_a_method_named_eval_is_not_reported(self):
        # `df.eval("a + b")` is somebody else's method.
        assert resolutions('import pandas\ndf.eval("a + b")\n') == []

    def test_a_computed_import_module_is_reported_with_no_handle(self):
        # Previously reported NOWHERE: not a site (no module name to report),
        # and there was no other list to put it in.
        found = resolutions("import importlib\nimportlib.import_module(name)\n")
        assert found == [{"kind": "import_module", "handle": None, "attribute": None, "line": 2}]

    def test_a_computed_dunder_import_is_reported(self):
        assert [r["kind"] for r in resolutions("__import__(name)\n")] == ["__import__"]

    def test_a_literal_import_module_stays_a_site_and_is_not_double_reported(self):
        source = 'import importlib\nimportlib.import_module("yaml")\n'
        assert [s["kind"] for s in sites(source)] == ["import", "dynamic"]
        assert resolutions(source) == []

    def test_import_module_with_no_arguments_is_not_reported(self):
        assert resolutions("import importlib\nimportlib.import_module()\n") == []

    def test_records_are_ordered_by_position(self):
        source = "import yaml\nimport os\n" "exec(a)\n" "getattr(os, n), getattr(yaml, n)\n"
        found = resolutions(source)
        assert [(r["kind"], r["handle"], r["line"]) for r in found] == [
            ("exec", None, 3),
            ("getattr", "os", 4),
            ("getattr", "yaml", 4),
        ]

    def test_two_records_on_one_line_are_ordered_by_column(self):
        # The line alone does not order these: `ast.walk` is breadth-first, so
        # the NESTED getattr is reached a level later than the flat one and
        # arrives second. Sorting on the line only (a real mutation of the sort
        # key) yields ("yaml", "os") -- AST-walk order, which the document
        # promises never to emit.
        found = resolutions("import yaml\nimport os\nf(getattr(os, n)), getattr(yaml, n)\n")
        assert [(r["handle"], r["line"]) for r in found] == [("os", 3), ("yaml", 3)]

    def test_a_file_with_no_dynamic_shapes_reports_an_empty_list(self, tmp_path):
        # Present and empty, never absent: "searched and found none" is a
        # different fact from "never looked".
        (tmp_path / "a.py").write_text("import yaml\nyaml.safe_load(x)\n")
        analyzed, _ = collect_imports(tmp_path)
        assert analyzed[0]["dynamicResolution"] == []

    def test_a_conditional_getattr_is_still_reported(self):
        assert [r["kind"] for r in resolutions("import yaml\nif x:\n    getattr(yaml, n)\n")] == ["getattr"]


class TestUnanalyzableFiles:
    """A file nobody could read must never look like a file with no imports."""

    def test_syntax_error_is_reported_with_a_reason(self, tmp_path):
        bad = tmp_path / "bad.py"
        bad.write_text("def broken(:\n")
        facts, failure = analyze_file(bad)
        assert facts is None
        assert failure.code == CODE_SYNTAX_ERROR
        assert "syntax error" in failure.reason

    def test_a_directory_scan_survives_an_unparseable_file(self, tmp_path):
        (tmp_path / "good.py").write_text("import yaml\n")
        (tmp_path / "bad.py").write_text("def broken(:\n")
        (tmp_path / "also_good.py").write_text("import os\n")

        analyzed, unanalyzable = collect_imports(tmp_path)

        assert sorted(Path(e["file"]).name for e in analyzed) == ["also_good.py", "good.py"]
        assert [Path(e["file"]).name for e in unanalyzable] == ["bad.py"]
        assert "syntax error" in unanalyzable[0]["reason"]
        assert unanalyzable[0]["kind"] == "file"

    def test_null_bytes_are_reported_not_raised(self, tmp_path):
        binary = tmp_path / "binary.py"
        binary.write_bytes(b"import os\x00\n")
        sites_found, failure = analyze_file(binary)
        assert sites_found is None
        assert failure.code in (CODE_PARSE_ERROR, CODE_SYNTAX_ERROR)
        assert failure.reason.startswith("parse error") or failure.reason.startswith("syntax error")

    def test_an_unreadable_file_is_reported_not_raised(self, tmp_path):
        missing, failure = analyze_file(tmp_path / "gone.py")
        assert missing is None
        assert failure.code == CODE_UNREADABLE
        assert failure.reason.startswith("unreadable:")

    def test_a_non_utf8_file_still_analyzes(self, tmp_path):
        # latin-1 fallback, same as --check: an encoding quirk is not a reason
        # to drop a file's imports from the report.
        latin1 = tmp_path / "latin1.py"
        latin1.write_bytes("import yaml  # caf\xe9\n".encode("latin-1"))
        found, failure = analyze_file(latin1)
        assert failure is None
        assert [s["module"] for s in found["sites"]] == ["yaml"]
        assert found["dynamicResolution"] == []

    def test_a_parseable_but_too_deep_file_lands_in_unanalyzable(self, tmp_path):
        # A 1200-branch elif chain parses fine but nests 1200 AST levels, so the
        # fact extraction hits the recursion limit. It must NOT come back as
        # "analyzed, imports nothing" -- the file really was not read.
        (tmp_path / "deep.py").write_text(nested_if_source(1200))
        (tmp_path / "ok.py").write_text("import yaml\n")

        analyzed, unanalyzable = collect_imports(tmp_path)

        assert [Path(e["file"]).name for e in analyzed] == ["ok.py"]
        assert [Path(e["file"]).name for e in unanalyzable] == ["deep.py"]
        assert unanalyzable[0]["reason"]
        assert unanalyzable[0]["kind"] == "file"

    def test_an_analysis_failure_is_reported_not_swallowed(self, tmp_path):
        # Version-independent: pin the arm itself rather than an interpreter's
        # recursion limit. Returning ([], None) here would be the exact lie this
        # mode forbids -- an unread file reported as importing nothing.
        good = tmp_path / "x.py"
        good.write_text("import yaml\n")
        with patch("import_facts.collect_file_facts", side_effect=RecursionError()):
            found, failure = analyze_file(good)
        assert found is None
        assert failure == (CODE_ANALYSIS_ERROR, "analysis error: RecursionError")

    def test_a_parse_failure_that_is_not_a_syntax_error_is_reported(self, tmp_path):
        # ValueError (null bytes on <= 3.11) and MemoryError (a pathological
        # expression) reach the same arm; 3.12 reclassified null bytes as a
        # SyntaxError, so patch rather than rely on the interpreter.
        good = tmp_path / "x.py"
        good.write_text("import yaml\n")
        for error in (ValueError("null bytes"), MemoryError()):
            with patch("import_facts.ast.parse", side_effect=error):
                found, failure = analyze_file(good)
            assert found is None
            assert failure == (CODE_PARSE_ERROR, "parse error: %s" % type(error).__name__)


class TestUnanalyzableDirectories:
    """A directory the walk could not open must not silently swallow its files."""

    def test_a_symlinked_directory_is_reported_as_not_followed(self, tmp_path):
        external = tmp_path / "external"
        external.mkdir()
        (external / "ext.py").write_text("import django\n")
        project = tmp_path / "project"
        project.mkdir()
        (project / "top.py").write_text("import yaml\n")
        (project / "linked").symlink_to(external, target_is_directory=True)

        analyzed, unanalyzable = collect_imports(project)

        # django is nowhere in the facts -- so the gap has to be visible.
        assert [Path(e["file"]).name for e in analyzed] == ["top.py"]
        assert [Path(e["file"]).name for e in unanalyzable] == ["linked"]
        assert unanalyzable[0]["kind"] == "directory"
        assert unanalyzable[0]["reason"] == SKIP_SYMLINKED_DIR

    def test_naming_the_symlink_as_the_target_scans_it(self, tmp_path):
        external = tmp_path / "external"
        external.mkdir()
        (external / "ext.py").write_text("import django\n")
        link = tmp_path / "linked"
        link.symlink_to(external, target_is_directory=True)

        analyzed, unanalyzable = collect_imports(link)

        assert [s["module"] for s in analyzed[0]["sites"]] == ["django"]
        assert unanalyzable == []

    @requires_unprivileged_posix
    def test_an_unlistable_directory_is_reported(self, tmp_path):
        blocked = tmp_path / "blocked"
        blocked.mkdir()
        (blocked / "hidden.py").write_text("import boto3\n")
        (tmp_path / "top.py").write_text("import yaml\n")
        os.chmod(blocked, 0o000)
        try:
            analyzed, unanalyzable = collect_imports(tmp_path)
        finally:
            os.chmod(blocked, 0o755)

        assert [Path(e["file"]).name for e in analyzed] == ["top.py"]
        assert [Path(e["file"]).name for e in unanalyzable] == ["blocked"]
        assert unanalyzable[0]["kind"] == "directory"
        assert unanalyzable[0]["reason"].startswith(SKIP_UNLISTABLE_DIR)

    def test_the_walk_error_handler_reports_the_directory(self):
        # Deterministic everywhere, including as root: the handler is what
        # os.walk calls, so pin it directly.
        seen = []
        handler = _skip_walk_error(lambda path, failure: seen.append((str(path), failure)))
        handler(OSError(13, "Permission denied", "/nope/blocked"))
        assert seen == [("/nope/blocked", (CODE_UNLISTABLE_DIRECTORY, "unlistable directory: Permission denied"))]

    def test_an_error_without_a_filename_is_not_reported_as_a_path(self):
        seen = []
        _skip_walk_error(lambda path, failure: seen.append((str(path), failure)))(OSError("no filename"))
        assert seen == []

    def test_hidden_and_vendored_directories_are_excluded_by_policy(self, tmp_path):
        # Excluded on purpose and documented, so they are NOT reported as gaps.
        for name in (".hidden", "node_modules", "__pycache__", "venv", "site-packages"):
            (tmp_path / name).mkdir()
            (tmp_path / name / "skip.py").write_text("import nope\n")
        (tmp_path / "top.py").write_text("import yaml\n")

        analyzed, unanalyzable = collect_imports(tmp_path)

        assert [Path(e["file"]).name for e in analyzed] == ["top.py"]
        assert unanalyzable == []

    def test_discovery_without_a_callback_still_returns_the_same_files(self, tmp_path):
        # --check / --cleanup pass no callback: same file list, no reporting.
        (tmp_path / "a.py").write_text("import yaml\n")
        sub = tmp_path / "sub"
        sub.mkdir()
        (sub / "b.py").write_text("import os\n")
        (tmp_path / "linked").symlink_to(sub, target_is_directory=True)

        skips = []
        with_callback = discover_python_files(tmp_path, True, lambda path, failure: skips.append(path))

        assert discover_python_files(tmp_path, True) == with_callback
        assert [p.name for p in skips] == ["linked"]

    def test_skipped_directories_are_counted_in_the_summary(self, tmp_path):
        external = tmp_path / "external"
        external.mkdir()
        (external / "ext.py").write_text("import django\n")
        project = tmp_path / "project"
        project.mkdir()
        (project / "top.py").write_text("import yaml\n")
        (project / "linked").symlink_to(external, target_is_directory=True)

        doc = build_imports_report(project, *collect_imports(project), 0)

        assert doc["summary"]["analyzed"] == 1
        assert doc["summary"]["unanalyzable"] == 1
        # scanned == analyzed + unanalyzable always holds.
        assert doc["summary"]["scanned"] == 2

    def test_reason_carries_no_machine_specific_path(self, tmp_path):
        bad = tmp_path / "bad.py"
        bad.write_text("def broken(:\n")
        assert str(tmp_path) not in analyze_file(bad)[1].reason

    def test_an_analyzed_file_with_no_imports_is_still_listed(self, tmp_path):
        (tmp_path / "empty.py").write_text("x = 1\n")
        analyzed, unanalyzable = collect_imports(tmp_path)
        assert len(analyzed) == 1 and analyzed[0]["sites"] == []
        assert unanalyzable == []


class TestUnanalyzableCodes:
    """The stable half of an ``unanalyzable`` entry: a code, not a sentence."""

    def test_the_registry_is_a_closed_set_without_duplicates(self):
        assert len(set(UNANALYZABLE_CODES)) == len(UNANALYZABLE_CODES)
        assert CODE_INTERNAL_ERROR in UNANALYZABLE_CODES

    def test_a_syntax_error_carries_the_code_beside_the_prose(self, tmp_path):
        (tmp_path / "bad.py").write_text("def broken(:\n")

        _, unanalyzable = collect_imports(tmp_path)

        assert unanalyzable[0]["code"] == CODE_SYNTAX_ERROR
        assert unanalyzable[0]["reason"].startswith("syntax error:")

    def test_an_unreadable_file_carries_its_code(self, tmp_path):
        # analyze_file's I/O arm, reached through the real document path.
        (tmp_path / "ok.py").write_text("import yaml\n")
        with patch("import_facts._read_source", side_effect=OSError(13, "Permission denied")):
            _, unanalyzable = collect_imports(tmp_path)

        assert unanalyzable[0]["code"] == CODE_UNREADABLE

    def test_an_analysis_failure_carries_its_code(self, tmp_path):
        (tmp_path / "ok.py").write_text("import yaml\n")
        with patch("import_facts.collect_file_facts", side_effect=RecursionError()):
            _, unanalyzable = collect_imports(tmp_path)

        assert unanalyzable[0]["code"] == CODE_ANALYSIS_ERROR

    def test_a_failure_analyze_file_never_promised_is_an_internal_error(self, tmp_path):
        # The defensive arm: a defect in this module is REPORTED, not raised,
        # and it is not dressed up as one of the honest failure modes.
        (tmp_path / "ok.py").write_text("import yaml\n")
        with patch("import_facts.analyze_file", side_effect=TypeError("boom")):
            _, unanalyzable = collect_imports(tmp_path)

        assert unanalyzable[0]["code"] == CODE_INTERNAL_ERROR
        assert unanalyzable[0]["kind"] == "file"

    def test_a_missing_payload_with_no_failure_is_still_reported(self, tmp_path):
        # analyze_file's contract says a failure accompanies a missing payload;
        # the fallback is stated rather than asserted, because a file in neither
        # list is the one outcome this document must never produce.
        (tmp_path / "ok.py").write_text("import yaml\n")
        with patch("import_facts.analyze_file", return_value=(None, None)):
            analyzed, unanalyzable = collect_imports(tmp_path)

        assert analyzed == []
        assert unanalyzable[0]["code"] == CODE_INTERNAL_ERROR

    def test_a_symlinked_directory_carries_its_code(self, tmp_path):
        external = tmp_path / "external"
        external.mkdir()
        (external / "ext.py").write_text("import django\n")
        project = tmp_path / "project"
        project.mkdir()
        (project / "linked").symlink_to(external, target_is_directory=True)

        _, unanalyzable = collect_imports(project)

        assert unanalyzable[0]["code"] == CODE_SYMLINKED_DIRECTORY
        assert unanalyzable[0]["kind"] == "directory"

    @requires_unprivileged_posix
    def test_an_unlistable_directory_carries_its_code(self, tmp_path):
        blocked = tmp_path / "blocked"
        blocked.mkdir()
        (blocked / "hidden.py").write_text("import boto3\n")
        os.chmod(blocked, 0o000)
        try:
            _, unanalyzable = collect_imports(tmp_path)
        finally:
            os.chmod(blocked, 0o755)

        assert unanalyzable[0]["code"] == CODE_UNLISTABLE_DIRECTORY

    def test_every_emitted_code_is_in_the_registry(self, tmp_path):
        # A code the registry does not list is a code no consumer can handle.
        (tmp_path / "bad.py").write_text("def broken(:\n")
        (tmp_path / "linked").symlink_to(tmp_path / "external", target_is_directory=True)
        (tmp_path / "external").mkdir()

        _, unanalyzable = collect_imports(tmp_path)

        assert len(unanalyzable) == 2
        assert all(e["code"] in UNANALYZABLE_CODES for e in unanalyzable)

    def test_the_code_is_appended_after_the_keys_that_shipped_before_it(self, tmp_path):
        # Additive: an older consumer reads the same keys, in the same order.
        (tmp_path / "bad.py").write_text("def broken(:\n")

        _, unanalyzable = collect_imports(tmp_path)

        assert list(unanalyzable[0]) == ["file", "kind", "reason", "code"]


class TestStubFiles:
    """``.pyi`` stubs: read by ``--imports``, invisible to the rewriting modes."""

    def test_a_stub_is_scanned_like_any_other_module(self, tmp_path):
        (tmp_path / "app.py").write_text("import yaml\n")
        (tmp_path / "stub.pyi").write_text("from cryptography import x509\n")

        analyzed, unanalyzable = collect_imports(tmp_path)

        assert [Path(e["file"]).name for e in analyzed] == ["app.py", "stub.pyi"]
        assert [site["module"] for site in analyzed[1]["sites"]] == ["cryptography"]
        assert unanalyzable == []

    def test_the_stub_is_in_a_list_and_in_the_count(self, tmp_path):
        # The issue's reproduction: app.py + broken.py + stub.pyi reported
        # "scanned": 2, with the stub in neither list -- silence, not a negative.
        (tmp_path / "app.py").write_text("import yaml\n")
        (tmp_path / "broken.py").write_text("def broken(:\n")
        (tmp_path / "stub.pyi").write_text("import boto3\n")

        analyzed, unanalyzable = collect_imports(tmp_path)
        doc = build_imports_report(tmp_path, analyzed, unanalyzable, 0)

        assert doc["summary"] == {
            "scanned": 3,
            "analyzed": 2,
            "unanalyzable": 1,
            "imports": 2,
            "exitCode": 0,
        }
        listed = [Path(e["file"]).name for e in analyzed] + [Path(e["file"]).name for e in unanalyzable]
        assert sorted(listed) == ["app.py", "broken.py", "stub.pyi"]

    def test_a_stub_that_does_not_parse_is_unanalyzable_not_absent(self, tmp_path):
        (tmp_path / "app.py").write_text("import yaml\n")
        (tmp_path / "bad.pyi").write_text("def broken(:\n")

        analyzed, unanalyzable = collect_imports(tmp_path)

        assert [Path(e["file"]).name for e in analyzed] == ["app.py"]
        assert [Path(e["file"]).name for e in unanalyzable] == ["bad.pyi"]
        assert unanalyzable[0]["kind"] == "file"

    def test_the_rewriting_modes_do_not_see_stubs(self, tmp_path):
        # --cleanup edits every file discovery hands it, so the widened suffix
        # set must stop at --imports. Pinned on the default, which is what
        # --check/--cleanup call.
        (tmp_path / "app.py").write_text("import yaml\n")
        (tmp_path / "stub.pyi").write_text("import boto3\n")

        assert [f.name for f in discover_python_files(tmp_path, True)] == ["app.py"]
        assert [f.name for f in discover_python_files(tmp_path, True, None, FACTS_SUFFIXES)] == [
            "app.py",
            "stub.pyi",
        ]

    def test_cleanup_over_a_tree_of_stubs_rewrites_none_of_them(self, tmp_path):
        # The altitude that matters: the failure mode here is DATA LOSS, and the
        # test above stops at the function that picks files. This one runs the
        # CLI over a tree and weighs the bytes. A stub's unused import is not
        # unused in the sense --cleanup means -- a stub exists to re-export --
        # so rewriting one would delete API, not dead code.
        #
        # Two independent guards stand between --cleanup and a stub (the suffix
        # set discovery is handed, and process_file's own suffix check), so this
        # only goes red when BOTH are gone -- which is the point of testing the
        # route rather than either boundary. Verified by removing both: the
        # stubs come back empty.
        (tmp_path / "pkg").mkdir()
        (tmp_path / "pkg" / "app.py").write_text("import os\nimport yaml\n\nprint(yaml)\n")
        stubs = {
            tmp_path / "pkg" / "app.pyi": "import os\nimport yaml\nfrom typing import Any\n",
            tmp_path / "pkg" / "deep" / "other.pyi": "import boto3\n",
        }
        (tmp_path / "pkg" / "deep").mkdir()
        for path, text in stubs.items():
            path.write_text(text)
        before = {path: path.read_bytes() for path in stubs}

        with patch.object(sys, "argv", ["checker.py", "--cleanup", str(tmp_path)]):
            main()

        for path, original in before.items():
            assert path.read_bytes() == original, path
        # No stub was even opened for writing, so no stub has a backup...
        assert sorted(p.name for p in tmp_path.rglob("*.backup")) == ["app.py.backup"]
        # ...and the .py beside them WAS rewritten, so this did not pass by
        # cleanup quietly doing nothing to the tree.
        assert (tmp_path / "pkg" / "app.py").read_text() == "import yaml\n\nprint(yaml)\n"

    def test_a_stub_beside_its_implementation_is_a_second_file(self, tmp_path):
        (tmp_path / "mod.py").write_text("import yaml\n")
        (tmp_path / "mod.pyi").write_text("import yaml\n")

        analyzed, _ = collect_imports(tmp_path)

        # Two files, two entries: the document reports files, not modules.
        assert [Path(e["file"]).name for e in analyzed] == ["mod.py", "mod.pyi"]


class TestDocument:
    """The envelope: identity fields shared with the findings document."""

    def test_envelope_identity_and_summary(self, tmp_path):
        (tmp_path / "a.py").write_text("import yaml\n")
        (tmp_path / "bad.py").write_text("def broken(:\n")
        analyzed, unanalyzable = collect_imports(tmp_path)

        doc = build_imports_report(tmp_path, analyzed, unanalyzable, 0)

        assert doc["tool"] == "Dependably.pycheck"
        assert doc["schemaVersion"] == FACTS_SCHEMA_VERSION == "1.1"
        assert doc["documentType"] == DOCUMENT_TYPE == "imports"
        assert isinstance(doc["toolVersion"], str) and doc["toolVersion"]
        assert doc["target"] == str(tmp_path)
        assert "findings" not in doc
        assert doc["summary"] == {
            "scanned": 2,
            "analyzed": 1,
            "unanalyzable": 1,
            "imports": 1,
            "exitCode": 0,
        }

    def test_the_facts_document_versions_independently_of_the_findings_one(self, tmp_path):
        # Two payloads behind one envelope identity: a shared number would have
        # to move whenever either grew, which tells a findings consumer that
        # something changed when nothing did.
        (tmp_path / "a.py").write_text("import yaml\n")
        analyzed, unanalyzable = collect_imports(tmp_path)

        doc = build_imports_report(tmp_path, analyzed, unanalyzable, 0)

        assert FACTS_SCHEMA_VERSION != SCHEMA_VERSION
        assert doc["schemaVersion"] == FACTS_SCHEMA_VERSION
        # ...and the findings document is untouched by this change.
        assert SCHEMA_VERSION == "1.0"

    def test_the_facts_schema_version_is_a_major_minor_pair(self, tmp_path):
        major, dot, minor = FACTS_SCHEMA_VERSION.partition(".")
        assert dot == "." and major.isdigit() and minor.isdigit()
        # A consumer gates on the major and proceeds on a newer minor; this
        # build is major 1, so that arm stays reachable rather than theoretical.
        assert major == "1" and int(minor) >= 1

    def test_summary_counts_the_sites_actually_emitted(self, tmp_path):
        (tmp_path / "a.py").write_text("import yaml\nimport os\n")
        analyzed, unanalyzable = collect_imports(tmp_path)
        filtered = filter_modules(analyzed, {"yaml"})

        doc = build_imports_report(tmp_path, filtered, unanalyzable, 0)

        assert doc["summary"]["imports"] == 1
        assert doc["summary"]["analyzed"] == 1  # the file was still scanned


class TestModuleFilter:
    """An emission filter only: it changes what is printed, never the facts."""

    def test_keeps_only_the_named_top_level_modules(self, tmp_path):
        (tmp_path / "a.py").write_text("import yaml\nimport os\nfrom click import echo\n")
        analyzed, _ = collect_imports(tmp_path)

        filtered = filter_modules(analyzed, {"yaml", "click"})

        assert sorted(s["module"] for s in filtered[0]["sites"]) == ["click", "yaml"]

    def test_matches_the_top_level_of_a_dotted_module(self, tmp_path):
        (tmp_path / "a.py").write_text("import google.genai\n")
        analyzed, _ = collect_imports(tmp_path)
        assert len(filter_modules(analyzed, {"google"})[0]["sites"]) == 1

    def test_every_scanned_file_is_still_listed(self, tmp_path):
        (tmp_path / "a.py").write_text("import os\n")
        analyzed, _ = collect_imports(tmp_path)

        filtered = filter_modules(analyzed, {"yaml"})

        assert len(filtered) == 1 and filtered[0]["sites"] == []

    def test_kept_sites_are_unchanged(self, tmp_path):
        (tmp_path / "a.py").write_text("import yaml\nyaml.load(1)\n")
        analyzed, _ = collect_imports(tmp_path)
        assert filter_modules(analyzed, {"yaml"})[0]["sites"] == analyzed[0]["sites"]

    def test_dynamic_resolution_survives_a_filter_that_removed_its_handle(self, tmp_path):
        # The filter drops the `os` SITE, and with it the only binding the
        # `getattr` record joins to -- yet the record stays, because it names a
        # binding rather than a module, and a filtered view that hid it would
        # under-report dynamic reach. The handle-less `exec` has no module a
        # filter could ever match, so it must survive every filter.
        (tmp_path / "a.py").write_text("import yaml\nimport os\ngetattr(os, n)\nexec(src)\n")
        analyzed, _ = collect_imports(tmp_path)

        filtered = filter_modules(analyzed, {"yaml"})

        assert [s["module"] for s in filtered[0]["sites"]] == ["yaml"]
        assert filtered[0]["dynamicResolution"] == analyzed[0]["dynamicResolution"]
        assert [(r["kind"], r["handle"]) for r in filtered[0]["dynamicResolution"]] == [
            ("getattr", "os"),
            ("exec", None),
        ]

    def test_parse_modules(self):
        assert parse_modules("yaml, click ,yaml") == {"yaml", "click"}
        assert parse_modules(None) is None

    def test_parse_modules_rejects_an_empty_filter(self):
        # An empty filter would silently emit nothing, which reads as "no imports".
        with pytest.raises(ValueError):
            parse_modules(" , ")


class TestDeterminism:
    """The same tree must produce the same document, byte for byte."""

    def _tree(self, root):
        (root / "b.py").write_text("import yaml\nimport os\nfrom click import echo\n")
        (root / "a.py").write_text("from . import sibling\n")
        sub = root / "sub"
        sub.mkdir()
        (sub / "c.py").write_text("def broken(:\n")

    def test_document_is_stable_across_runs(self, tmp_path):
        self._tree(tmp_path)

        first = build_imports_report(tmp_path, *collect_imports(tmp_path), 0)
        second = build_imports_report(tmp_path, *collect_imports(tmp_path), 0)

        assert json.dumps(first) == json.dumps(second)

    def test_files_are_ordered_by_path_not_filesystem_order(self, tmp_path):
        self._tree(tmp_path)
        analyzed, unanalyzable = collect_imports(tmp_path)
        assert [Path(e["file"]).name for e in analyzed] == ["a.py", "b.py"]
        assert [Path(e["file"]).name for e in unanalyzable] == ["c.py"]

    def test_sites_are_ordered_within_a_file(self, tmp_path):
        self._tree(tmp_path)
        analyzed, _ = collect_imports(tmp_path)
        b_py = [e for e in analyzed if Path(e["file"]).name == "b.py"][0]
        assert [s["line"] for s in b_py["sites"]] == [1, 2, 3]

    def test_site_order_does_not_depend_on_the_reported_line(self):
        # 3.9 reports every name of a parenthesized from-import on the
        # statement's opening line, 3.10+ on its own line. Ordering by `line`
        # would therefore differ between interpreters for this exact file, so
        # the order comes from the statement plus the name's position in it.
        found = sites("from pkg import (\n    zeta,\n    alpha,\n)\nimport zzz, aaa\n")
        assert [s["bindings"][0] for s in found] == ["zeta", "alpha", "zzz", "aaa"]

    def test_unanalyzable_entries_are_sorted_by_path(self, tmp_path):
        # Deliberately mixes a skipped DIRECTORY in with the broken files.
        # Broken files arrive already sorted (discovery sorts them), so a
        # files-only fixture still passes with the sort removed; the directory
        # entry is appended in walk order, and is what makes the sort load
        # bearing.
        for name in ("z.py", "a.py", "m.py"):
            (tmp_path / name).write_text("def broken(:\n")
        real = tmp_path / "pkg"
        real.mkdir()
        (real / "mod.py").write_text("import yaml\n")
        (tmp_path / "b_link").symlink_to(real, target_is_directory=True)

        _, unanalyzable = collect_imports(tmp_path)

        assert [Path(e["file"]).name for e in unanalyzable] == [
            "a.py",
            "b_link",
            "m.py",
            "z.py",
        ]

    def test_a_file_named_exactly_dot_py_is_still_scanned(self, tmp_path):
        # `Path(".py").suffix` is "" -- the name is all stem -- so a suffix
        # test drops this file from every mode with no `unanalyzable` entry,
        # while `glob("*.py")` matched it. A path that vanishes unremarked is
        # the one thing this document exists to prevent.
        (tmp_path / ".py").write_text("import yaml\n")

        analyzed, unanalyzable = collect_imports(tmp_path)

        assert unanalyzable == []
        assert [Path(f["file"]).name for f in analyzed] == [".py"]
        assert analyzed[0]["sites"][0]["module"] == "yaml"


class TestNewFieldDeterminism:
    """``imported`` / ``bareUse`` / ``dynamicResolution`` must not wobble."""

    SOURCE = (
        "import yaml\n"
        "import google.genai\n"
        "from a.b import c as d\n"
        "import importlib\n"
        "\n\n"
        "def go(name, monkeypatch):\n"
        '    monkeypatch.setattr(yaml.loader, "Loader", stub)\n'
        "    getattr(google.genai, name)\n"
        "    exec(name)\n"
        "    importlib.import_module(name)\n"
        '    return globals()["d"], d, register(yaml)\n'
    )

    def _document(self, interpreter, root):
        env = dict(os.environ)
        env["PYTHONHASHSEED"] = "0" if interpreter is None else env.get("PYTHONHASHSEED", "0")
        return subprocess.run(
            [interpreter or sys.executable, CHECKER, "--imports", str(root)],
            capture_output=True,
            text=True,
            env=env,
        )

    def _write(self, root):
        (root / "app.py").write_text(self.SOURCE)

    def test_new_fields_do_not_depend_on_the_hash_seed(self, tmp_path):
        # Every new field is built from sets (bare reads, handles), so an
        # unsorted emission would ride PYTHONHASHSEED straight into the bytes.
        self._write(tmp_path)
        env = dict(os.environ)
        documents = []
        for seed in ("0", "1", "12345"):
            env["PYTHONHASHSEED"] = seed
            run = subprocess.run(
                [sys.executable, CHECKER, "--imports", str(tmp_path)],
                capture_output=True,
                text=True,
                env=env,
            )
            assert run.returncode == 0, run.stderr
            documents.append(run.stdout)
        assert len(set(documents)) == 1

    def test_new_fields_do_not_depend_on_the_interpreter_version(self, tmp_path):
        # `line` is the one field allowed to differ across versions (3.9 has no
        # per-alias position info), so compare the rest.
        interpreters = other_interpreters()
        if not interpreters:
            pytest.skip("no second interpreter version available on this machine")
        self._write(tmp_path)
        mine = self._document(None, tmp_path)
        assert mine.returncode == 0, mine.stderr
        expected = json.loads(mine.stdout)["imports"]
        for interpreter in interpreters:
            run = self._document(interpreter, tmp_path)
            assert run.returncode == 0, run.stderr
            theirs = json.loads(run.stdout)["imports"]
            assert [f["dynamicResolution"] for f in theirs] == [f["dynamicResolution"] for f in expected]
            for file_theirs, file_mine in zip(theirs, expected):
                for site_theirs, site_mine in zip(file_theirs["sites"], file_mine["sites"]):
                    assert site_theirs["imported"] == site_mine["imported"]
                    assert site_theirs["bareUse"] == site_mine["bareUse"]


class TestImportsCli:
    """The CLI mode: one JSON document on stdout, exit 0, no gate."""

    def _run(self, argv, capsys):
        with patch.object(sys, "argv", argv):
            code = main()
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    def test_emits_one_clean_json_document(self, tmp_path, capsys):
        (tmp_path / "a.py").write_text("import yaml\nyaml.load(1)\n")

        code, out, _ = self._run(["checker.py", "--imports", str(tmp_path)], capsys)

        assert code == 0
        doc = json.loads(out)  # raises unless stdout is exactly one JSON document
        assert doc["documentType"] == "imports"
        assert doc["imports"][0]["sites"][0]["attributes"] == ["load"]

    def test_exits_zero_even_when_a_file_was_unanalyzable(self, tmp_path, capsys):
        (tmp_path / "a.py").write_text("import yaml\n")
        (tmp_path / "bad.py").write_text("def broken(:\n")

        code, out, _ = self._run(["checker.py", "--imports", str(tmp_path)], capsys)

        # A report, not a gate: unanalyzable files are reported, not failures.
        assert code == 0
        doc = json.loads(out)
        assert doc["summary"]["unanalyzable"] == 1
        assert doc["unanalyzable"][0]["reason"].startswith("syntax error")

    def test_status_goes_to_stderr(self, tmp_path, capsys):
        (tmp_path / "a.py").write_text("import yaml\n")

        code, out, err = self._run(["checker.py", "--imports", "--verbose", str(tmp_path)], capsys)

        assert code == 0
        json.loads(out)
        assert "Collecting import facts" in err

    def test_modules_flag_filters_the_output(self, tmp_path, capsys):
        (tmp_path / "a.py").write_text("import yaml\nimport os\n")

        _, out, _ = self._run(["checker.py", "--imports", "--modules", "yaml", str(tmp_path)], capsys)

        doc = json.loads(out)
        assert [s["module"] for s in doc["imports"][0]["sites"]] == ["yaml"]

    def test_modules_flag_leaves_dynamic_resolution_whole(self, tmp_path, capsys):
        # End to end: the emitted document still carries every record, key
        # present and populated, even though the filter removed the site that
        # bound the handle one of them names.
        (tmp_path / "a.py").write_text("import yaml\nimport os\ngetattr(os, n)\nexec(src)\n")

        _, out, _ = self._run(["checker.py", "--imports", "--modules", "yaml", str(tmp_path)], capsys)

        entry = json.loads(out)["imports"][0]
        assert [s["module"] for s in entry["sites"]] == ["yaml"]
        assert entry["dynamicResolution"] == [
            {"kind": "getattr", "handle": "os", "attribute": None, "line": 3},
            {"kind": "exec", "handle": None, "attribute": None, "line": 4},
        ]

    def test_empty_modules_filter_is_a_usage_error(self, tmp_path, capsys):
        (tmp_path / "a.py").write_text("import yaml\n")
        with pytest.raises(SystemExit) as excinfo:
            self._run(["checker.py", "--imports", "--modules", ",", str(tmp_path)], capsys)
        assert excinfo.value.code == 2

    def test_no_recursive_limits_the_scan(self, tmp_path, capsys):
        (tmp_path / "a.py").write_text("import yaml\n")
        sub = tmp_path / "sub"
        sub.mkdir()
        (sub / "b.py").write_text("import os\n")

        _, out, _ = self._run(["checker.py", "--imports", "--no-recursive", str(tmp_path)], capsys)

        doc = json.loads(out)
        assert doc["summary"]["scanned"] == 1

    def test_fail_on_is_inert(self, tmp_path, capsys):
        # Facts have no severity; --fail-on must not turn a report into a gate.
        (tmp_path / "a.py").write_text("import yaml\n")

        code, out, _ = self._run(
            ["checker.py", "--imports", "--fail-on", "severity=info", str(tmp_path)],
            capsys,
        )

        assert code == 0
        assert json.loads(out)["summary"]["exitCode"] == 0

    def test_imports_is_mutually_exclusive_with_check(self, tmp_path):
        f = tmp_path / "a.py"
        f.write_text("import yaml\n")
        with pytest.raises(SystemExit):
            setup_argument_parser().parse_args(["--check", "--imports", str(f)])

    def test_single_file_target(self, tmp_path, capsys):
        f = tmp_path / "a.py"
        f.write_text("from google import genai\n")

        _, out, _ = self._run(["checker.py", "--imports", str(f)], capsys)

        doc = json.loads(out)
        assert doc["summary"]["scanned"] == 1
        assert doc["imports"][0]["sites"][0]["qualified"] == "google.genai"
