"""Build a deterministic demo repository with the git command line.

This is the only module of gitscope that starts a process. It is a developer
tool: the reader never imports it, and the server only reads the repository it
produces. Every git call receives an argument list and no shell, and runs with
a fixed environment that ignores the user's configuration, so the same seed and
commit count always produce the same commit ids.

The history mixes linear commits, topic branches merged with ``--no-ff``, text
and binary files in nested directories and an annotated tag. The objects are
then repacked with deltas, and the commits made after the repack stay loose.
"""

import os
import random
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

DEFAULT_SEED: Final = 7
"""Seed used when the caller does not pass one."""
DEFAULT_COMMITS: Final = 120
"""Number of commits used when the caller does not pass one."""
MIN_COMMITS: Final = 10
"""Smallest accepted commit count: room for the topic branches and the loose tail."""
MAX_COMMITS: Final = 10_000
"""Largest accepted commit count; bounds the build time."""

_EPOCH: Final = 1_577_836_800  # 2020-01-01T00:00:00Z
_START_SPAN: Final = 365 * 24 * 3600
_MIN_GAP: Final = 600
_MAX_GAP: Final = 7200
_AUTHORS: Final = (
    ("Ada Demo", "ada@example.com"),
    ("Grace Demo", "grace@example.com"),
    ("Linus Demo", "linus@example.com"),
)
_DIRECTORIES: Final = (
    "src",
    "src/core",
    "src/core/io",
    "docs",
    "docs/guide",
    "assets",
    "tests/unit",
)
_EXTENSIONS: Final = ("py", "md", "txt", "bin")
_MODULE_SLOTS: Final = 40
_WORDS: Final = ("alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta")
_CREATE_CHANCE: Final = 0.35
_DELETE_CHANCE: Final = 0.07
_TAG_NAME: Final = "v1.0"
_TOPIC_COMMITS: Final = 2
# Two topic commits, one commit on main while the topic is open, and the merge.
_TOPIC_COST: Final = _TOPIC_COMMITS + 2
_TOPIC_CHANCE: Final = 0.25
_LOOSE_AFTER_REPACK: Final = 2
_REPACK_ARGS: Final = ("repack", "-adf", "--depth=50", "--window=250")
_CONFIG: Final = (
    "-c",
    "init.defaultBranch=main",
    "-c",
    "gc.auto=0",
    "-c",
    "maintenance.auto=false",
    "-c",
    "pack.threads=1",
)
_TIMEOUT_SECONDS: Final = 120
_MAX_DIAGNOSTIC_CHARS: Final = 500


@dataclass(frozen=True, slots=True)
class _Stamp:
    """Date and identity that git records for one operation."""

    when: str
    name: str
    email: str


_INIT_STAMP: Final = _Stamp(f"{_EPOCH} +0000", "gitscope demo", "demo@example.com")


def build_demo(dest: Path, seed: int = DEFAULT_SEED, commits: int = DEFAULT_COMMITS) -> None:
    """Build a bare demo repository at ``dest``.

    The same ``seed`` and ``commits`` always produce the same ``HEAD`` commit id
    and the same refs. The history is built in a scratch directory next to
    ``dest`` and moved into place only when complete, so a failed build leaves
    no partial repository behind.

    Args:
        dest: Directory to create; it must not exist. Its parent is created if needed.
        seed: Seed of the pseudo-random choices, dates and file contents.
        commits: Number of commits in the history, merges included.

    Raises:
        ValueError: If ``commits`` is outside ``MIN_COMMITS``..``MAX_COMMITS``.
        FileExistsError: If ``dest`` already exists.
        RuntimeError: If git is not installed or a git command fails.
    """
    if not MIN_COMMITS <= commits <= MAX_COMMITS:
        raise ValueError(f"commits must be between {MIN_COMMITS} and {MAX_COMMITS}: {commits}")
    if dest.is_symlink() or dest.exists():
        raise FileExistsError(f"{dest} already exists")
    executable = _git_executable()
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".demo-", dir=dest.parent) as scratch:
        root = Path(scratch)
        home = root / "home"
        work_tree = root / "work"
        staged = root / "demo.git"
        home.mkdir()
        work_tree.mkdir()
        _execute(
            [executable, *_CONFIG, "init", "--bare", "-q", str(staged)],
            env=_environment(home, _INIT_STAMP),
            cwd=root,
        )
        git = _Git(executable, staged, work_tree, home)
        _Builder(random.Random(seed), git, work_tree).build(commits)
        staged.rename(dest)


def _git_executable() -> str:
    """Return the git binary found on ``PATH``.

    Raises:
        RuntimeError: If git is not installed.
    """
    found = shutil.which("git")
    if found is None:
        raise RuntimeError("git is not installed")
    return found


def _environment(home: Path, stamp: _Stamp) -> dict[str, str]:
    """Return the fixed environment of every git call: no user configuration, fixed identity."""
    return {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "LC_ALL": "C",
        "GIT_AUTHOR_NAME": stamp.name,
        "GIT_AUTHOR_EMAIL": stamp.email,
        "GIT_AUTHOR_DATE": stamp.when,
        "GIT_COMMITTER_NAME": stamp.name,
        "GIT_COMMITTER_EMAIL": stamp.email,
        "GIT_COMMITTER_DATE": stamp.when,
    }


def _execute(argv: Sequence[str], *, env: dict[str, str], cwd: Path) -> None:
    """Run one git command, raising ``RuntimeError`` with git's diagnostics on failure."""
    try:
        subprocess.run(
            list(argv),
            cwd=cwd,
            env=env,
            capture_output=True,
            check=True,
            shell=False,
            timeout=_TIMEOUT_SECONDS,
        )
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode("utf-8", "replace").strip()[:_MAX_DIAGNOSTIC_CHARS]
        raise RuntimeError(f"git failed while building the demo: {detail}") from exc


class _Git:
    """Runs git against one bare repository and one work tree."""

    def __init__(self, executable: str, git_dir: Path, work_tree: Path, home: Path) -> None:
        """Bind the repository and work tree that later commands operate on.

        Args:
            executable: Absolute path of the git binary.
            git_dir: The bare repository directory.
            work_tree: Directory holding the working files.
            home: Directory used as ``HOME`` by every command.
        """
        self._executable = executable
        self._git_dir = git_dir
        self._work_tree = work_tree
        self._home = home

    def run(self, args: Sequence[str], stamp: _Stamp) -> None:
        """Run ``git <args>`` on the repository, recording ``stamp`` in any new object.

        Args:
            args: Git sub-command and its arguments; passed as a list, never through a shell.
            stamp: Date and identity for the operation.
        """
        argv = [
            self._executable,
            *_CONFIG,
            f"--git-dir={self._git_dir}",
            f"--work-tree={self._work_tree}",
            *args,
        ]
        _execute(argv, env=_environment(self._home, stamp), cwd=self._work_tree)


class _Builder:
    """Makes the commits of the demo history, one pseudo-random step at a time."""

    def __init__(self, rng: random.Random, git: _Git, work_tree: Path) -> None:
        """Create a builder that draws every choice from ``rng``.

        Args:
            rng: Source of all randomness; it fixes the history completely.
            git: Runner of the git commands.
            work_tree: Directory where the working files are written.
        """
        self._rng = rng
        self._git = git
        self._work_tree = work_tree
        self._clock = _EPOCH + rng.randrange(_START_SPAN)
        self._paths: list[str] = []

    def build(self, commits: int) -> None:
        """Make ``commits`` commits, tag the history, repack it and add a loose tail.

        Args:
            commits: Total number of commits, including the loose tail.
        """
        before_repack = commits - _LOOSE_AFTER_REPACK
        made = 0
        topics = 0
        while made < before_repack:
            can_branch = made > 0 and before_repack - made >= _TOPIC_COST
            if can_branch and self._rng.random() < _TOPIC_CHANCE:
                topics += 1
                self._topic(topics)
                made += _TOPIC_COST
            else:
                self._linear_commit()
                made += 1
        self._git.run(["tag", "-a", "-m", "Demo release 1.0", _TAG_NAME], self._stamp())
        self._git.run(list(_REPACK_ARGS), self._stamp())
        for _ in range(_LOOSE_AFTER_REPACK):
            self._linear_commit()

    def _stamp(self) -> _Stamp:
        """Advance the clock and pick the author of the next operation."""
        self._clock += self._rng.randint(_MIN_GAP, _MAX_GAP)
        name, email = self._rng.choice(_AUTHORS)
        return _Stamp(f"{self._clock} +0000", name, email)

    def _commit(self, message: str) -> None:
        """Stage every change in the work tree and commit it with ``message``."""
        stamp = self._stamp()
        self._git.run(["add", "-A"], stamp)
        self._git.run(["commit", "-q", "-m", message], stamp)

    def _linear_commit(self) -> None:
        """Commit one random edit of the files that live on the current branch."""
        self._commit(self._edit_main())

    def _topic(self, index: int) -> None:
        """Develop a topic branch in its own directory and merge it with ``--no-ff``.

        Topic files never overlap with files edited on main while the branch is
        open, so the merge is always clean.

        Args:
            index: Number of the topic, used in its branch name and directory.
        """
        name = f"topic-{index}"
        self._git.run(["checkout", "-q", "-b", name], self._stamp())
        created: list[str] = []
        for step in range(_TOPIC_COMMITS):
            rel = f"topics/{name}/part{step}.{self._rng.choice(_EXTENSIONS)}"
            self._write(rel, self._fresh(rel))
            self._commit(f"Add {rel}")
            created.append(rel)
        self._git.run(["checkout", "-q", "main"], self._stamp())
        self._linear_commit()
        self._git.run(["merge", "--no-ff", "-q", "-m", f"Merge {name}", name], self._stamp())
        self._paths.extend(created)

    def _edit_main(self) -> str:
        """Apply one random edit to a file of main and return the commit message."""
        roll = self._rng.random()
        if not self._paths or roll < _CREATE_CHANCE:
            rel = self._new_path()
            self._write(rel, self._fresh(rel))
            if rel not in self._paths:
                self._paths.append(rel)
            return f"Add {rel}"
        if roll < _CREATE_CHANCE + _DELETE_CHANCE:
            rel = self._paths.pop(self._rng.randrange(len(self._paths)))
            (self._work_tree / rel).unlink()
            return f"Remove {rel}"
        rel = self._rng.choice(self._paths)
        self._modify(rel)
        return f"Update {rel}"

    def _new_path(self) -> str:
        """Pick a path in one of the nested directories, with a random extension."""
        directory = self._rng.choice(_DIRECTORIES)
        slot = self._rng.randrange(_MODULE_SLOTS)
        return f"{directory}/module{slot}.{self._rng.choice(_EXTENSIONS)}"

    def _fresh(self, rel: str) -> bytes:
        """Return new content for ``rel``: random bytes for binaries, lines of text otherwise."""
        if rel.endswith(".bin"):
            return self._rng.randbytes(self._rng.randint(64, 4096))
        return self._text(self._rng.randint(20, 60))

    def _modify(self, rel: str) -> None:
        """Change an existing file: append lines to text, flip one byte of a binary."""
        target = self._work_tree / rel
        if rel.endswith(".bin"):
            changed = bytearray(target.read_bytes())
            position = self._rng.randrange(len(changed))
            changed[position] = (changed[position] + self._rng.randint(1, 255)) % 256
            target.write_bytes(bytes(changed))
        else:
            target.write_bytes(target.read_bytes() + self._text(self._rng.randint(1, 3)))

    def _text(self, lines: int) -> bytes:
        """Return ``lines`` lines of ASCII text drawn from the word list."""
        rows = (f"{self._rng.choice(_WORDS)} {self._rng.randrange(10_000)}\n" for _ in range(lines))
        return "".join(rows).encode("ascii")

    def _write(self, rel: str, data: bytes) -> None:
        """Write ``data`` to ``rel`` inside the work tree, creating its directories."""
        target = self._work_tree / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
