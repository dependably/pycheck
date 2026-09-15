"""The documented documents must be documents this build can emit.

Every JSON sample in ``readme.md`` is read by somebody deciding what to gate
on, so a sample is a claim about the tool. The one that prompted this file
printed ``"toolVersion": "1.5.0"`` beside ``"schemaVersion": "1.1"`` -- a pair
no build has ever produced, since 1.5.0 emits schema ``1.0`` (the premise of the
section forty lines below it). A consumer could reasonably have gated on the
tool version it saw there.

The samples are checked against the constants rather than against each other:
``toolVersion`` is ``checker.__version__``, and ``schemaVersion`` is whichever
of the two schema constants ``documentType`` selects -- the split this release
exists for. The wheel filenames in ``INSTALL.md`` are checked the same way, for
the same reason: they are commands someone pastes, and ``python -m build``
names the artefact after the version in ``pyproject.toml``.
"""

import json
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from checker import SCHEMA_VERSION, __version__  # noqa: E402
from import_facts import DOCUMENT_TYPE, FACTS_SCHEMA_VERSION  # noqa: E402

REPO_ROOT = os.path.join(os.path.dirname(__file__), "..", "..")


def read(name):
    with open(os.path.join(REPO_ROOT, name), "r", encoding="utf-8") as handle:
        return handle.read()


def envelope_samples(text):
    """Every fenced JSON block that parses and carries the shared envelope."""
    found = []
    for match in re.finditer(r"```json\n(.*?)```", text, re.S):
        try:
            doc = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue  # an excerpt, not a whole document
        if isinstance(doc, dict) and "tool" in doc:
            found.append((text[: match.start()].count("\n") + 1, doc))
    return found


README_SAMPLES = envelope_samples(read("readme.md"))


def test_the_readme_shows_both_document_types():
    # If this ever finds fewer, the checks below stopped covering something
    # rather than started passing.
    kinds = sorted(doc.get("documentType", "findings") for _, doc in README_SAMPLES)
    assert kinds == ["findings", DOCUMENT_TYPE]


@pytest.mark.parametrize("line,doc", README_SAMPLES, ids=lambda value: str(value) if isinstance(value, int) else "")
def test_a_readme_sample_is_a_document_this_build_emits(line, doc):
    expected = FACTS_SCHEMA_VERSION if doc.get("documentType") == DOCUMENT_TYPE else SCHEMA_VERSION
    assert doc["toolVersion"] == __version__, f"readme.md:{line}"
    assert doc["schemaVersion"] == expected, f"readme.md:{line}"


def test_the_install_guide_names_artefacts_this_version_builds():
    text = read("INSTALL.md")
    named = set(re.findall(r"dependably_pycheck-([0-9][^-\s]*?)(?:-py3-none-any\.whl|\.tar\.gz)", text))
    assert named == {__version__}
