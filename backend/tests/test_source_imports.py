"""Static check: the library never starts a process or a shell.

The source is parsed with :mod:`ast` rather than imported, so every module is
checked, including those the test suite never loads. Only ``demo.py`` may
start processes; it is exempt because it is not part of the library yet.
"""

import ast
from pathlib import Path
from typing import Final

import pytest

SOURCE: Final = Path(__file__).resolve().parents[1] / "src" / "gitscope"
_EXEMPT_MODULES: Final = frozenset({"demo.py"})
_FORBIDDEN_MODULES: Final = frozenset({"subprocess"})
_FORBIDDEN_OS_NAMES: Final = frozenset({"system", "popen"})


def forbidden_uses(source: str) -> list[str]:
    """Return a description of every import or call that starts a process in ``source``.

    Flagged are imports of ``subprocess`` (including aliased and ``from`` forms),
    ``from os import system`` or ``popen``, and any attribute access to
    ``os.system`` or ``os.popen``.

    Args:
        source: Python source text.

    Returns:
        One entry per offending node, with its line number; empty when clean.
    """
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in _FORBIDDEN_MODULES:
                    found.append(f"import {alias.name} (line {node.lineno})")
        elif isinstance(node, ast.ImportFrom):
            if node.module is not None and node.module.split(".")[0] in _FORBIDDEN_MODULES:
                found.append(f"from {node.module} (line {node.lineno})")
            if node.module == "os":
                for alias in node.names:
                    if alias.name in _FORBIDDEN_OS_NAMES:
                        found.append(f"from os import {alias.name} (line {node.lineno})")
        elif (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "os"
            and node.attr in _FORBIDDEN_OS_NAMES
        ):
            found.append(f"os.{node.attr} (line {node.lineno})")
    return found


def _library_sources() -> list[Path]:
    """Return every library module that must not start processes."""
    return sorted(path for path in SOURCE.rglob("*.py") if path.name not in _EXEMPT_MODULES)


def test_library_modules_are_found() -> None:
    """The scan covers the library, so an empty scan cannot pass silently."""
    names = {path.name for path in _library_sources()}
    assert {"repo.py", "pack.py", "idx.py", "delta.py"} <= names


def test_no_library_module_starts_a_process() -> None:
    """No library module imports ``subprocess`` or calls ``os.system`` or ``os.popen``."""
    violations = {
        path.relative_to(SOURCE).as_posix(): forbidden_uses(path.read_text(encoding="utf-8"))
        for path in _library_sources()
    }
    assert {name: found for name, found in violations.items() if found} == {}


@pytest.mark.parametrize(
    "source",
    [
        "import subprocess",
        "import subprocess as sp",
        "import os.path, subprocess",
        "from subprocess import run",
        "import os\nos.system('true')",
        "import os\nos.popen('true')",
        "from os import system",
        "from os import path, popen",
    ],
)
def test_detector_flags_process_use(source: str) -> None:
    """Each form of process use is reported by the detector."""
    assert forbidden_uses(source)


@pytest.mark.parametrize(
    "source",
    [
        "",
        "import os\nos.path.join('a', 'b')",
        "import subprocessing_helpers",
        "from . import subprocess",
        "from os import path",
        "system = 1\npopen = 2",
        "import shutil\nshutil.which('git')",
    ],
)
def test_detector_accepts_clean_source(source: str) -> None:
    """Names that merely resemble the forbidden ones are not reported."""
    assert forbidden_uses(source) == []
