"""Run the git command line with a fixed, isolated environment.

The differential tests compare gitscope with git itself. Every call here passes
an argument list and never involves a shell. The environment fixes the identity,
the dates, the home directory and the configuration: no system or global config
is read, so the same history always yields the same object ids.
"""

import os
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Final

FIXED_DATE: Final = "1700000000 +0000"
"""Author and committer date used unless a caller passes another one."""
_IDENTITY: Final = {
    "GIT_AUTHOR_NAME": "gitscope tests",
    "GIT_AUTHOR_EMAIL": "tests@example.com",
    "GIT_COMMITTER_NAME": "gitscope tests",
    "GIT_COMMITTER_EMAIL": "tests@example.com",
}
_TIMEOUT_SECONDS: Final = 60


def git_executable() -> str | None:
    """Return the path of the git binary found on ``PATH``, or ``None`` if there is none."""
    return shutil.which("git")


def run_git(
    repo: Path,
    args: Sequence[str],
    *,
    home: Path,
    date: str = FIXED_DATE,
    stdin: bytes | None = None,
) -> bytes:
    """Run git inside ``repo`` and return its standard output.

    Args:
        repo: Working directory for the command.
        args: Arguments after ``git``; passed as a list, never through a shell.
        home: Directory used as ``HOME``; it must already exist and hold no
            configuration that the test depends on.
        date: Value of ``GIT_AUTHOR_DATE`` and ``GIT_COMMITTER_DATE``.
        stdin: Bytes written to the standard input of git, if any.

    Returns:
        The bytes git wrote to standard output.

    Raises:
        RuntimeError: If git is not installed.
        subprocess.CalledProcessError: If git exits with a non-zero status.
            Its ``stderr`` attribute holds git's diagnostics.
    """
    executable = git_executable()
    if executable is None:
        raise RuntimeError("git is not installed")
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_DATE": date,
        "GIT_COMMITTER_DATE": date,
        "LC_ALL": "C",
        **_IDENTITY,
    }
    completed = subprocess.run(
        [executable, "-c", "init.defaultBranch=main", *args],
        cwd=repo,
        env=env,
        input=stdin,
        capture_output=True,
        check=True,
        shell=False,
        timeout=_TIMEOUT_SECONDS,
    )
    return completed.stdout
