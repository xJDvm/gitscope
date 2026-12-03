"""Tests for the deterministic demo repository and its command line entry point."""

from pathlib import Path
from typing import Final

import pytest
from fastapi import FastAPI
from gitcli import git_executable, run_git

from gitscope.__main__ import main
from gitscope.demo import DEFAULT_COMMITS, DEFAULT_SEED, MAX_COMMITS, MIN_COMMITS, build_demo
from gitscope.repo import Repository

pytestmark = pytest.mark.skipif(git_executable() is None, reason="git is not installed")

PACK_OBJECT_TYPES: Final = frozenset({"commit", "tree", "blob", "tag"})


def _no_serve(app: FastAPI, host: str, port: int) -> None:
    """Stand in for the server: these tests never listen on a socket."""


def _git(repo: Path, home: Path, *args: str) -> str:
    """Run git in ``repo`` and return its standard output without the trailing newline."""
    return run_git(repo, args, home=home).decode("utf-8").rstrip("\n")


@pytest.fixture(scope="module")
def home(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A directory used as ``HOME`` by the git queries of this module."""
    return tmp_path_factory.mktemp("home")


@pytest.fixture(scope="module")
def demo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The demo repository built with the default seed and commit count."""
    dest = tmp_path_factory.mktemp("demo") / "demo.git"
    build_demo(dest)
    return dest


def test_same_seed_gives_same_head(tmp_path: Path, demo: Path, home: Path) -> None:
    """Building twice with the same seed yields the same HEAD and the same refs."""
    again = tmp_path / "again.git"
    build_demo(again, seed=DEFAULT_SEED, commits=DEFAULT_COMMITS)
    assert _git(again, home, "rev-parse", "HEAD") == _git(demo, home, "rev-parse", "HEAD")
    assert _git(again, home, "for-each-ref") == _git(demo, home, "for-each-ref")


def test_different_seed_gives_different_head(tmp_path: Path, home: Path) -> None:
    """Changing the seed changes the history, so the HEAD differs."""
    first = tmp_path / "first.git"
    second = tmp_path / "second.git"
    build_demo(first, seed=1, commits=MIN_COMMITS)
    build_demo(second, seed=2, commits=MIN_COMMITS)
    assert _git(first, home, "rev-parse", "HEAD") != _git(second, home, "rev-parse", "HEAD")


@pytest.mark.parametrize("commits", [MIN_COMMITS, 25])
def test_commit_count_is_exact(tmp_path: Path, home: Path, commits: int) -> None:
    """The history has exactly the requested number of commits, merges included."""
    dest = tmp_path / "demo.git"
    build_demo(dest, commits=commits)
    assert _git(dest, home, "rev-list", "--count", "HEAD") == str(commits)


def test_history_has_branches_tag_and_nested_binaries(demo: Path, home: Path) -> None:
    """The demo has ``main``, merge commits, an annotated tag and nested binary files."""
    assert _git(demo, home, "symbolic-ref", "HEAD") == "refs/heads/main"
    assert int(_git(demo, home, "rev-list", "--merges", "--count", "HEAD")) > 0
    assert _git(demo, home, "cat-file", "-t", "refs/tags/v1.0") == "tag"
    files = _git(demo, home, "ls-tree", "-r", "--name-only", "HEAD").splitlines()
    assert any(name.count("/") >= 2 for name in files)
    assert any(name.endswith(".bin") for name in files)


def test_packs_hold_deltas_and_loose_objects_remain(demo: Path, home: Path) -> None:
    """The repack leaves deltas in the packs, and the commits after it stay loose."""
    loose = int(
        next(
            line.split()[1]
            for line in _git(demo, home, "count-objects", "-v").splitlines()
            if line.startswith("count:")
        )
    )
    assert loose > 0
    indexes = sorted((demo / "objects" / "pack").glob("*.idx"))
    assert indexes
    deltas = 0
    for index in indexes:
        for line in _git(demo, home, "verify-pack", "-v", str(index)).splitlines():
            fields = line.split()
            if len(fields) == 7 and fields[1] in PACK_OBJECT_TYPES:
                deltas += 1
    assert deltas > 0


def test_repository_reads_every_object(demo: Path, home: Path) -> None:
    """Every object git lists is found by gitscope, with the same type and id."""
    listed = _git(
        demo, home, "cat-file", "--batch-all-objects", "--batch-check=%(objectname) %(objecttype)"
    ).splitlines()
    kinds = dict(line.split(" ", 1) for line in listed)
    assert len(kinds) == len(listed) > DEFAULT_COMMITS
    repo = Repository.open(demo)
    assert set(repo.iter_all_oids()) == set(kinds)
    for oid, kind in kinds.items():
        obj = repo.read(oid)
        assert obj.oid == oid
        assert obj.kind == kind


@pytest.mark.parametrize("commits", [MIN_COMMITS - 1, MAX_COMMITS + 1])
def test_rejects_commit_counts_out_of_range(tmp_path: Path, commits: int) -> None:
    """Commit counts outside the accepted range are refused before anything is written."""
    dest = tmp_path / "demo.git"
    with pytest.raises(ValueError):
        build_demo(dest, commits=commits)
    assert not dest.exists()


def test_refuses_existing_destination(tmp_path: Path) -> None:
    """An existing destination is never overwritten."""
    dest = tmp_path / "demo.git"
    dest.mkdir()
    with pytest.raises(FileExistsError):
        build_demo(dest)


def test_main_without_demo_flag_explains_and_exits(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without ``--demo`` the program exits with status 2 and says what to do."""
    assert main([], demo_path=tmp_path / "demo.git", environ={}, serve=_no_serve) == 2
    err = capsys.readouterr().err
    assert "--demo" in err
    assert not (tmp_path / "demo.git").exists()


def test_main_builds_demo_once(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """``--demo`` builds the repository, and a second run reports it without rebuilding."""
    target = tmp_path / "data" / "demo.git"
    assert main(["--demo"], demo_path=target, serve=_no_serve) == 0
    assert "built" in capsys.readouterr().out
    assert (target / "HEAD").is_file()
    assert main(["--demo"], demo_path=target, serve=_no_serve) == 0
    assert "already present" in capsys.readouterr().out


def test_main_reports_missing_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without git on ``PATH`` the build fails with a message and status 1."""
    monkeypatch.setenv("PATH", str(tmp_path))
    assert main(["--demo"], demo_path=tmp_path / "demo.git", serve=_no_serve) == 1
    assert "git is not installed" in capsys.readouterr().err
