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
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

# Add src directory to path for imports
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from checker import (  # noqa: E402
    SKIP_SYMLINKED_DIR,
    SKIP_UNLISTABLE_DIR,
    _skip_walk_error,
    discover_python_files,
    main,
    parse_modules,
    setup_argument_parser,
)
from import_facts import (  # noqa: E402
    DOCUMENT_TYPE,
    analyze_file,
    build_imports_report,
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


class TestUnanalyzableFiles:
    """A file nobody could read must never look like a file with no imports."""

    def test_syntax_error_is_reported_with_a_reason(self, tmp_path):
        bad = tmp_path / "bad.py"
        bad.write_text("def broken(:\n")
        assert analyze_file(bad)[0] is None
        assert "syntax error" in analyze_file(bad)[1]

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
        sites_found, reason = analyze_file(binary)
        assert sites_found is None
        assert reason.startswith("parse error") or reason.startswith("syntax error")

    def test_an_unreadable_file_is_reported_not_raised(self, tmp_path):
        missing, reason = analyze_file(tmp_path / "gone.py")
        assert missing is None
        assert reason.startswith("unreadable:")

    def test_a_non_utf8_file_still_analyzes(self, tmp_path):
        # latin-1 fallback, same as --check: an encoding quirk is not a reason
        # to drop a file's imports from the report.
        latin1 = tmp_path / "latin1.py"
        latin1.write_bytes("import yaml  # caf\xe9\n".encode("latin-1"))
        found, reason = analyze_file(latin1)
        assert reason is None
        assert [s["module"] for s in found] == ["yaml"]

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
            found, reason = analyze_file(good)
        assert found is None
        assert reason == "analysis error: RecursionError"

    def test_a_parse_failure_that_is_not_a_syntax_error_is_reported(self, tmp_path):
        # ValueError (null bytes on <= 3.11) and MemoryError (a pathological
        # expression) reach the same arm; 3.12 reclassified null bytes as a
        # SyntaxError, so patch rather than rely on the interpreter.
        good = tmp_path / "x.py"
        good.write_text("import yaml\n")
        for error in (ValueError("null bytes"), MemoryError()):
            with patch("import_facts.ast.parse", side_effect=error):
                found, reason = analyze_file(good)
            assert found is None
            assert reason == "parse error: %s" % type(error).__name__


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
        handler = _skip_walk_error(lambda p, r: seen.append((str(p), r)))
        handler(OSError(13, "Permission denied", "/nope/blocked"))
        assert seen == [("/nope/blocked", "unlistable directory: Permission denied")]

    def test_an_error_without_a_filename_is_not_reported_as_a_path(self):
        seen = []
        _skip_walk_error(lambda p, r: seen.append((str(p), r)))(OSError("no filename"))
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
        with_callback = discover_python_files(tmp_path, True, lambda p, r: skips.append(p))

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
        assert str(tmp_path) not in analyze_file(bad)[1]

    def test_an_analyzed_file_with_no_imports_is_still_listed(self, tmp_path):
        (tmp_path / "empty.py").write_text("x = 1\n")
        analyzed, unanalyzable = collect_imports(tmp_path)
        assert len(analyzed) == 1 and analyzed[0]["sites"] == []
        assert unanalyzable == []


class TestDocument:
    """The envelope: identity fields shared with the findings document."""

    def test_envelope_identity_and_summary(self, tmp_path):
        (tmp_path / "a.py").write_text("import yaml\n")
        (tmp_path / "bad.py").write_text("def broken(:\n")
        analyzed, unanalyzable = collect_imports(tmp_path)

        doc = build_imports_report(tmp_path, analyzed, unanalyzable, 0)

        assert doc["tool"] == "Dependably.pycheck"
        assert doc["schemaVersion"] == "1.0"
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
