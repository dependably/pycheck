# Installation Guide

## Installation Methods

### 1. Install from Source (Development)

```bash
# Clone the repository
git clone https://gitlab.northwardlabs.ca/dependably/pycheck.git
cd pycheck

# Create a virtual environment (recommended)
python -m venv .venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate

# Install in development mode
pip install -e .

# Or install with the dev extras, from the private Dependably registry
# (this is exactly what `make install` runs; see method 3 for credentials)
PIP_CONFIG_FILE=./pip.conf pip install -e ".[dev]"
```

### 2. Build and Install a Distribution Package

The distribution is `Dependably.pycheck` (this checkout is version `1.6.1`, from
`pyproject.toml` — that file is the authority if this line ever drifts). Build the
wheel and source distribution locally, then install the built artifact:

```bash
# Install the build front-end (one time)
pip install build

# Build the wheel + sdist into dist/
python -m build

# Install the freshly built wheel
pip install dist/dependably_pycheck-1.6.1-py3-none-any.whl

# Or install the source distribution
pip install dist/dependably_pycheck-1.6.1.tar.gz
```

`python -m build` normalizes the project name (`Dependably.pycheck`) to
`dependably_pycheck` in the artifact filenames, so the produced files are
`dependably_pycheck-<version>-py3-none-any.whl` and
`dependably_pycheck-<version>.tar.gz`. The editable install in method 1
(`pip install -e .`) avoids the filename entirely and is the simplest path for
development.

### 3. Install from the private Dependably registry

`Dependably.pycheck` is published to the **private Dependably registry only**. It is
**not on public PyPI** and will not be — an install must therefore name the private
index:

```bash
pip install --index-url https://dependably.northwardlabs.ca/simple/ Dependably.pycheck
```

Credentials do not belong in the URL. Put them in `~/.netrc` (`chmod 600`):

```
machine dependably.northwardlabs.ca
  login ci
  password <your REGISTRY_KEY token>
```

Or point pip at the `pip.conf` committed in this repo, which sets the same index (that
is what `make install` does):

```bash
PIP_CONFIG_FILE=./pip.conf pip install "Dependably.pycheck"
```

The registry serves the versions that have actually been released, which can lag this
checkout — `git tag` and `CHANGELOG.md` are what say which. The mode itself needs 1.4.0
or later; past that, gate on the DOCUMENT rather than on the tool. `documentType` says
which document you are holding and `schemaVersion` says what is in it, independently of
the tool's own version (see the readme's `schemaVersion` section). The one gap that rule
cannot close backwards is 1.5.0's `imported` / `bareUse` / `dynamicResolution`, which
were added while the number stayed at `1.0` — that is exactly why the number now moves,
and a consumer that must run against a 1.4.0/1.5.0 build has to probe for those keys.
From `schemaVersion` `1.1` (pycheck 1.6.0, which also reads `.pyi` stubs and carries a
machine-stable `code` on every `unanalyzable` entry) the version is the answer.

## Usage

After installation, the tool provides three command-line entry points, all of them
the same program (`pyproject.toml`'s `[project.scripts]`):

### Command Line Usage

```bash
# Canonical command (matches the package and repo name)
pycheck --check src/
pycheck --cleanup myfile.py

# Backward-compatible aliases
python-import-checker --check src/
import-checker --cleanup myfile.py --verbose
```

### Python Module Usage

```python
from src import ImportChecker, ImportCheckerError

# Create checker instance
checker = ImportChecker(check_mode=True, verbose=True)

# Process a file or directory
from pathlib import Path
checker.run(Path("myfile.py"))
```

## Requirements

- Python 3.9 or higher
- No external dependencies (uses only Python standard library)

## Development Dependencies (Optional)

- pytest >= 6.0.0
- black >= 22.0.0
- flake8 >= 4.0.0
- mypy >= 0.900