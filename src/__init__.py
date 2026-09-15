"""
Python Library Checker

A tool to analyze Python files for unused imports and optionally clean them up.
"""

from .checker import ImportChecker, ImportCheckerError, ImportInfo, __version__, main
from .validators import (
    ValidationError,
    ValidationResult,
    discover_config_files,
    run_validators,
)

# Re-exported, never restated. A second literal is a second place to forget:
# this module sat at 1.2.4 while `checker.__version__` -- the one `--version`
# prints and the one the JSON envelope carries as `toolVersion` -- had moved
# four releases on. `pyproject.toml` and `checker.py` are the two the release
# bump touches; there is no third now.
__all__ = [
    "__version__",
    "ImportChecker",
    "ImportCheckerError",
    "ImportInfo",
    "main",
    "ValidationResult",
    "ValidationError",
    "run_validators",
    "discover_config_files",
]
