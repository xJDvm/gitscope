"""Command line entry point: ``python -m gitscope``.

The server is configured through the environment:

* ``GITSCOPE_REPOS``: comma-separated ``name=path`` pairs. The names are the keys
  that clients use; the paths must not contain commas. Without it the server
  serves the demo repository at ``backend/data/demo.git``.
* ``GITSCOPE_HOST``: address to bind; defaults to ``127.0.0.1``.
* ``GITSCOPE_PORT``: port to bind; defaults to ``8767``.

With ``--demo`` the demo repository is built if it is missing and is the only
repository served. The server binds to localhost unless configured otherwise.
"""

import argparse
import os
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Final

import uvicorn
from fastapi import FastAPI

from gitscope.api import create_app
from gitscope.demo import build_demo
from gitscope.errors import GitFormatError
from gitscope.limits import Limits
from gitscope.repo import Repository

DEFAULT_DEMO_PATH: Final = Path(__file__).resolve().parents[2] / "data" / "demo.git"
"""Location of the demo repository: ``backend/data/demo.git``, outside the source tree."""
DEMO_NAME: Final = "demo"
"""Name under which the demo repository is served."""
DEFAULT_HOST: Final = "127.0.0.1"
"""Address the server binds to unless ``GITSCOPE_HOST`` says otherwise."""
DEFAULT_PORT: Final = 8767
"""Port the server binds to unless ``GITSCOPE_PORT`` says otherwise."""
_MAX_CONFIG_CHARS: Final = 8192
_MAX_HOST_CHARS: Final = 253
_NAME_PATTERN: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_PORT_PATTERN: Final = re.compile(r"[0-9]{1,5}")
_MAX_PORT: Final = 65535

Serve = Callable[[FastAPI, str, int], None]
"""Runs an application on a host and port; blocks until the server stops."""


class ConfigError(Exception):
    """Raised when the environment holds a setting that cannot be used."""


def _serve(app: FastAPI, host: str, port: int) -> None:
    """Run ``app`` with uvicorn on ``host`` and ``port`` until the process stops."""
    uvicorn.run(app, host=host, port=port)


def main(
    argv: Sequence[str] | None = None,
    *,
    demo_path: Path = DEFAULT_DEMO_PATH,
    environ: Mapping[str, str] | None = None,
    serve: Serve = _serve,
) -> int:
    """Run the command line program.

    Args:
        argv: Arguments after the program name; ``None`` reads ``sys.argv``.
        demo_path: Where the demo repository is built and served from.
        environ: Environment to configure the server from; ``None`` reads ``os.environ``.
        serve: Runs the application. The default starts uvicorn.

    Returns:
        The process exit status: 0 once the server has stopped, 1 if the demo
        cannot be built, 2 if the configuration is unusable.
    """
    parser = argparse.ArgumentParser(
        prog="python -m gitscope",
        description="Commit graph and churn heat map for local git repositories.",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="build the demo repository at backend/data/demo.git if it is missing "
        "and serve only that repository",
    )
    args = parser.parse_args(argv)
    env = os.environ if environ is None else environ
    try:
        host, port = _endpoint(env)
        if args.demo:
            repos: dict[str, Path] = {DEMO_NAME: demo_path}
        else:
            repos = _configured_repos(env, demo_path)
    except ConfigError as exc:
        print(f"gitscope: {exc}", file=sys.stderr)
        return 2
    if args.demo:
        status = _ensure_demo(demo_path)
        if status != 0:
            return status
    limits = Limits()
    for name, path in repos.items():
        try:
            Repository.open(path, limits=limits)
        except GitFormatError:
            print(f"gitscope: cannot open repository {name!r}", file=sys.stderr)
            return 2
    serve(create_app(repos, limits), host, port)
    return 0


def parse_repos(value: str) -> dict[str, Path]:
    """Parse the value of ``GITSCOPE_REPOS`` into repository names and paths.

    Args:
        value: Comma-separated ``name=path`` pairs, such as ``core=/srv/core.git``.

    Returns:
        The paths by name, in the order given.

    Raises:
        ConfigError: If the value is too long, an entry is malformed, or a name
            is repeated.
    """
    if len(value) > _MAX_CONFIG_CHARS:
        raise ConfigError(f"GITSCOPE_REPOS is longer than {_MAX_CONFIG_CHARS} characters")
    repos: dict[str, Path] = {}
    for entry in value.split(","):
        name, separator, path = entry.partition("=")
        if not separator or not path or _NAME_PATTERN.fullmatch(name) is None:
            raise ConfigError(
                "GITSCOPE_REPOS entries must be name=path, with a name of letters, "
                "digits, '.', '_' or '-' starting with a letter or digit"
            )
        if name in repos:
            raise ConfigError(f"GITSCOPE_REPOS names {name!r} more than once")
        repos[name] = Path(path).resolve()
    return repos


def parse_port(value: str) -> int:
    """Parse a TCP port given as decimal digits.

    Raises:
        ConfigError: If the value is not a decimal number from 1 to 65535.
    """
    if _PORT_PATTERN.fullmatch(value) is None or not 1 <= int(value) <= _MAX_PORT:
        raise ConfigError(f"GITSCOPE_PORT must be a port number from 1 to {_MAX_PORT}")
    return int(value)


def _endpoint(env: Mapping[str, str]) -> tuple[str, int]:
    """Return the host and port to bind, applying the defaults for unset values."""
    host = env.get("GITSCOPE_HOST") or DEFAULT_HOST
    if len(host) > _MAX_HOST_CHARS:
        raise ConfigError(f"GITSCOPE_HOST is longer than {_MAX_HOST_CHARS} characters")
    port_text = env.get("GITSCOPE_PORT")
    port = DEFAULT_PORT if not port_text else parse_port(port_text)
    return host, port


def _configured_repos(env: Mapping[str, str], demo_path: Path) -> dict[str, Path]:
    """Return the repositories named by ``GITSCOPE_REPOS``, or the demo repository.

    Raises:
        ConfigError: If no repository is configured and the demo is not built.
    """
    value = env.get("GITSCOPE_REPOS")
    if value:
        return parse_repos(value)
    if not demo_path.exists():
        raise ConfigError(
            "no repository configured: set GITSCOPE_REPOS, or pass --demo to build "
            "and serve the demo repository"
        )
    return {DEMO_NAME: demo_path}


def _ensure_demo(demo_path: Path) -> int:
    """Build the demo repository unless it exists; return the exit status for it."""
    if demo_path.exists():
        print(f"demo repository already present: {demo_path}")
        return 0
    try:
        build_demo(demo_path)
    except RuntimeError as exc:
        print(f"gitscope: {exc}", file=sys.stderr)
        return 1
    print(f"demo repository built: {demo_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
