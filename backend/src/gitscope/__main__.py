"""Command line entry point: ``python -m gitscope --demo``.

The HTTP server is not implemented yet, so without ``--demo`` the program says
so and exits with status 2. With ``--demo`` it builds the demo repository at
``backend/data/demo.git`` unless that directory already exists.
"""

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Final

from gitscope.demo import build_demo

DEFAULT_DEMO_PATH: Final = Path(__file__).resolve().parents[2] / "data" / "demo.git"
"""Location of the demo repository: ``backend/data/demo.git``, outside the source tree."""


def main(argv: Sequence[str] | None = None, *, demo_path: Path = DEFAULT_DEMO_PATH) -> int:
    """Run the command line program.

    Args:
        argv: Arguments after the program name; ``None`` reads ``sys.argv``.
        demo_path: Where ``--demo`` builds the demo repository.

    Returns:
        The process exit status: 0 on success, 1 if the demo cannot be built,
        2 if ``--demo`` is missing.
    """
    parser = argparse.ArgumentParser(
        prog="python -m gitscope",
        description="Commit graph and churn heat map for local git repositories.",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="build the demo repository at backend/data/demo.git if it is missing",
    )
    args = parser.parse_args(argv)
    if not args.demo:
        print(
            "gitscope: the HTTP server is not implemented yet; "
            "pass --demo to build the demo repository",
            file=sys.stderr,
        )
        return 2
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
