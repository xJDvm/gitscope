"""Tests of the server configuration and of the command line start-up path."""

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from gitcli import git_executable, run_git
from hypothesis import given, settings
from hypothesis import strategies as st

from gitscope.__main__ import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    ConfigError,
    main,
    parse_port,
    parse_repos,
)

pytestmark = pytest.mark.skipif(git_executable() is None, reason="git is not installed")

Started = tuple[FastAPI, str, int]


class _Recorder:
    """Stands in for the server and remembers what it was asked to run."""

    def __init__(self) -> None:
        self.calls: list[Started] = []

    def __call__(self, app: FastAPI, host: str, port: int) -> None:
        self.calls.append((app, host, port))


def _bare_repo(root: Path, home: Path, name: str) -> Path:
    """Create an empty bare repository named ``name`` under ``root`` and return its path."""
    path = root / name
    run_git(root, ["init", "-q", "--bare", str(path)], home=home)
    return path


@pytest.fixture
def home(tmp_path: Path) -> Path:
    """A directory used as ``HOME`` by the git commands of these tests."""
    path = tmp_path / "home"
    path.mkdir()
    return path


def test_parse_repos_keeps_names_and_resolves_paths(tmp_path: Path) -> None:
    """Each ``name=path`` pair maps the name to the resolved path, in order."""
    repos = parse_repos(f"core={tmp_path}/a.git,docs={tmp_path}/b.git")
    assert list(repos) == ["core", "docs"]
    assert repos["core"] == (tmp_path / "a.git").resolve()


@pytest.mark.parametrize(
    "value",
    [
        "",
        "core",
        "core=",
        "=/srv/repo.git",
        "bad name=/srv/repo.git",
        "-start=/srv/repo.git",
        "core=/srv/a.git,core=/srv/b.git",
        "x" * 65 + "=/srv/repo.git",
        "core=/srv/repo.git," + "y" * 9000,
    ],
)
def test_parse_repos_rejects_bad_entries(value: str) -> None:
    """Empty entries, bad names, repeated names and oversized values are configuration errors."""
    with pytest.raises(ConfigError):
        parse_repos(value)


@settings(max_examples=100, deadline=None)
@given(value=st.text(max_size=200))
def test_parse_repos_either_returns_valid_names_or_refuses(value: str) -> None:
    """Arbitrary text never escapes as another exception, and accepted names are well formed."""
    try:
        repos = parse_repos(value)
    except ConfigError:
        return
    assert repos
    for name in repos:
        assert 1 <= len(name) <= 64
        assert name[0].isascii() and name[0].isalnum()


@pytest.mark.parametrize(("text", "port"), [("1", 1), ("8767", 8767), ("65535", 65535)])
def test_parse_port_accepts_port_numbers(text: str, port: int) -> None:
    """Decimal digits from 1 to 65535 are accepted as ports."""
    assert parse_port(text) == port


@pytest.mark.parametrize(
    "text", ["0", "65536", "-1", "+80", " 80", "80 ", "8o", "", "123456", "٨٠"]
)
def test_parse_port_rejects_everything_else(text: str) -> None:
    """Zero, out-of-range values, signs, spaces, letters and non-ASCII digits are refused."""
    with pytest.raises(ConfigError):
        parse_port(text)


def test_defaults_bind_to_localhost_only() -> None:
    """The default address is the loopback interface and the default port is 8767."""
    assert DEFAULT_HOST == "127.0.0.1"
    assert DEFAULT_PORT == 8767


def test_main_serves_the_configured_repositories(tmp_path: Path, home: Path) -> None:
    """With ``GITSCOPE_REPOS`` the server gets exactly those repositories, on the defaults."""
    repo = _bare_repo(tmp_path, home, "core.git")
    recorder = _Recorder()
    status = main(
        [],
        demo_path=tmp_path / "missing.git",
        environ={"GITSCOPE_REPOS": f"core={repo}"},
        serve=recorder,
    )
    assert status == 0
    ((app, host, port),) = recorder.calls
    assert (host, port) == (DEFAULT_HOST, DEFAULT_PORT)
    assert isinstance(app, FastAPI)
    with TestClient(app) as client:
        assert client.get("/api/repos").json()["repos"][0]["name"] == "core"


def test_main_honours_host_and_port_from_the_environment(tmp_path: Path, home: Path) -> None:
    """``GITSCOPE_HOST`` and ``GITSCOPE_PORT`` replace the defaults."""
    repo = _bare_repo(tmp_path, home, "core.git")
    recorder = _Recorder()
    main(
        [],
        demo_path=tmp_path / "missing.git",
        environ={"GITSCOPE_REPOS": f"core={repo}", "GITSCOPE_HOST": "::1", "GITSCOPE_PORT": "9000"},
        serve=recorder,
    )
    assert [(host, port) for _, host, port in recorder.calls] == [("::1", 9000)]


def test_empty_environment_values_mean_the_defaults(tmp_path: Path, home: Path) -> None:
    """An empty ``GITSCOPE_HOST`` or ``GITSCOPE_PORT`` counts as unset."""
    repo = _bare_repo(tmp_path, home, "core.git")
    recorder = _Recorder()
    main(
        [],
        demo_path=tmp_path / "missing.git",
        environ={"GITSCOPE_REPOS": f"core={repo}", "GITSCOPE_HOST": "", "GITSCOPE_PORT": ""},
        serve=recorder,
    )
    assert [(host, port) for _, host, port in recorder.calls] == [(DEFAULT_HOST, DEFAULT_PORT)]


def test_bad_port_is_a_configuration_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unusable port stops the start-up with status 2 and no server."""
    recorder = _Recorder()
    status = main(
        [], demo_path=tmp_path / "demo.git", environ={"GITSCOPE_PORT": "70000"}, serve=recorder
    )
    assert status == 2
    assert "GITSCOPE_PORT" in capsys.readouterr().err
    assert recorder.calls == []


def test_missing_repositories_without_demo_explain_what_to_do(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """With no repository configured and no demo built, the message names both remedies."""
    recorder = _Recorder()
    status = main([], demo_path=tmp_path / "demo.git", environ={}, serve=recorder)
    assert status == 2
    err = capsys.readouterr().err
    assert "GITSCOPE_REPOS" in err
    assert "--demo" in err
    assert recorder.calls == []


def test_unopenable_repository_stops_the_start_up(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A configured path that is not a git repository is reported by name, without its path."""
    recorder = _Recorder()
    status = main(
        [],
        demo_path=tmp_path / "demo.git",
        environ={"GITSCOPE_REPOS": f"core={tmp_path}"},
        serve=recorder,
    )
    assert status == 2
    err = capsys.readouterr().err
    assert "'core'" in err
    assert str(tmp_path) not in err
    assert recorder.calls == []


def test_demo_flag_serves_only_the_demo(tmp_path: Path, home: Path) -> None:
    """``--demo`` builds the demo, then serves it alone even when repositories are configured."""
    other = _bare_repo(tmp_path, home, "other.git")
    demo = tmp_path / "data" / "demo.git"
    recorder = _Recorder()
    status = main(
        ["--demo"],
        demo_path=demo,
        environ={"GITSCOPE_REPOS": f"other={other}"},
        serve=recorder,
    )
    assert status == 0
    ((app, _, _),) = recorder.calls
    with TestClient(app) as client:
        names = [repo["name"] for repo in client.get("/api/repos").json()["repos"]]
    assert names == ["demo"]
    assert (demo / "HEAD").is_file()
