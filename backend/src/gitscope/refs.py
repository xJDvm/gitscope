"""Reader for ``HEAD``, loose refs and ``packed-refs``.

A repository keeps its refs in three places. ``HEAD`` names the current branch
or holds a detached object id. Files under ``refs/`` hold one ref each. The
``packed-refs`` file lists refs in bulk, and an annotated tag may be followed
by a ``^`` line with the id of the object it peels to. A loose ref overrides
the packed entry with the same name.

Files are read only when they resolve inside the git directory, so a symlink
cannot make the reader open anything elsewhere on disk.
"""

import itertools
import os
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from gitscope.errors import GitFormatError
from gitscope.limits import Limits
from gitscope.objects import Oid, is_oid

_DEFAULT_LIMITS: Final = Limits()
_MAX_SYMREF_DEPTH: Final = 5
_MAX_REF_FILE_BYTES: Final = 4096
_MAX_REF_NAME_BYTES: Final = 1024
# Longest accepted line of packed-refs, in characters; a name is at most 1024 bytes.
_MAX_PACKED_LINE: Final = 4096
# Directory entries under refs/ that may be visited, as a multiple of max_ref_count.
# Invalid or duplicate names are skipped but still count, so the walk stays bounded.
_MAX_VISITED_FACTOR: Final = 10
_SYMREF_PREFIX: Final = "ref: "
_FORBIDDEN_CHARS: Final = frozenset(" ~^:?*[\\")


@dataclass(frozen=True, slots=True)
class Refs:
    """The refs of a repository.

    Attributes:
        head: Object id that ``HEAD`` resolves to, or ``None`` for an unborn branch.
        head_target: Full name of the ref that ``HEAD`` points to, or ``None``
            when ``HEAD`` holds an object id directly.
        refs: Object id of every valid ref that resolves, sorted by name.
        peeled: Object id that each packed annotated tag peels to, by ref name.
    """

    head: Oid | None
    head_target: str | None
    refs: dict[str, Oid]
    peeled: dict[str, Oid]


@dataclass(frozen=True, slots=True)
class _Symref:
    """A ref file holding ``ref: <target>``.

    Attributes:
        target: Full name of the ref this one points to.
    """

    target: str


def is_valid_ref_name(name: str) -> bool:
    """Return whether ``name`` is an acceptable full ref name.

    The rules are those of ``git check-ref-format`` for names with at least one
    slash. No component may be empty, start with ``.`` or end with ``.lock``.
    The name may not contain ``..`` or ``@{``, may not end with ``.``, and may
    not contain ASCII control characters, spaces, DEL or any of ``~ ^ : ? * [ \\``.
    Names that are not valid UTF-8 or exceed 1024 bytes are rejected as well.

    Args:
        name: Candidate ref name, such as ``refs/heads/main``.

    Returns:
        ``True`` when the name may be used as a ref.
    """
    try:
        encoded = name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    if not 0 < len(encoded) <= _MAX_REF_NAME_BYTES or "/" not in name:
        return False
    if name.endswith(".") or ".." in name or "@{" in name:
        return False
    if any(ord(char) < 0x20 or ord(char) == 0x7F or char in _FORBIDDEN_CHARS for char in name):
        return False
    return all(
        part and not part.startswith(".") and not part.endswith(".lock") for part in name.split("/")
    )


def read_refs(git_dir: Path, *, limits: Limits = _DEFAULT_LIMITS) -> Refs:
    """Read ``HEAD``, the loose refs and ``packed-refs`` of a git directory.

    Loose refs override packed refs of the same name, and a packed peel line
    is dropped when a loose ref replaces its ref. Symbolic refs are followed
    through at most five levels. Refs whose names are invalid are skipped,
    together with their peel lines. Symlinks that resolve outside ``git_dir``
    are ignored, and symlinked directories are not descended into.

    Args:
        git_dir: The ``.git`` directory or a bare repository directory.
        limits: Caps on the number of refs and on the size of packed-refs.

    Returns:
        The refs of the repository. A ref that resolves to nothing is omitted,
        and ``head`` is ``None`` for an unborn branch.

    Raises:
        GitFormatError: If the git directory cannot be resolved, ``HEAD`` is
            missing or unreadable, a ref file or packed-refs line is malformed,
            there are more than ``limits.max_ref_count`` refs, ``refs/`` cannot
            be listed or holds more than ten times ``limits.max_ref_count``
            entries, a symbolic ref chain is deeper than five levels, or
            packed-refs or a ref file exceeds its size cap.
    """
    try:
        root = git_dir.resolve()
    except (OSError, RuntimeError) as exc:
        raise GitFormatError("cannot resolve the git directory") from exc
    table = _RefTable(limits.max_ref_count)
    _load_packed_refs(root, limits, table)
    _load_loose_refs(root, table, _MAX_VISITED_FACTOR * limits.max_ref_count)

    head_raw = _read_contained(root, root / "HEAD", _MAX_REF_FILE_BYTES)
    if head_raw is None:
        raise GitFormatError("HEAD is missing or points outside the git directory")
    head_value = _parse_ref_value(head_raw)
    head_target: str | None = None
    head: Oid | None
    if isinstance(head_value, _Symref):
        head_target = head_value.target
        head = _follow(head_target, table, hops=1)
    else:
        head = head_value

    resolved = dict(table.direct)
    for name in table.symbolic:
        oid = _follow(name, table, hops=0)
        if oid is not None:
            resolved[name] = oid
    return Refs(
        head=head,
        head_target=head_target,
        refs=dict(sorted(resolved.items())),
        peeled=dict(sorted(table.peeled.items())),
    )


class _RefTable:
    """Ref values gathered from packed-refs and loose files before resolution."""

    def __init__(self, max_refs: int) -> None:
        """Create an empty table.

        Args:
            max_refs: Largest number of distinct ref names the table accepts.
        """
        self.direct: dict[str, Oid] = {}
        self.symbolic: dict[str, str] = {}
        self.peeled: dict[str, Oid] = {}
        self._max_refs = max_refs

    def set_direct(self, name: str, oid: Oid) -> None:
        """Record a ref that holds an object id, replacing any earlier value."""
        self._admit(name)
        self.symbolic.pop(name, None)
        self.peeled.pop(name, None)
        self.direct[name] = oid

    def set_symbolic(self, name: str, target: str) -> None:
        """Record a ref that points to another ref, replacing any earlier value."""
        self._admit(name)
        self.direct.pop(name, None)
        self.peeled.pop(name, None)
        self.symbolic[name] = target

    def set_peeled(self, name: str, oid: Oid) -> None:
        """Record the peeled object id of a ref."""
        self.peeled[name] = oid

    def _admit(self, name: str) -> None:
        """Reject a new name once the table holds ``max_refs`` names."""
        if name in self.direct or name in self.symbolic:
            return
        if len(self.direct) + len(self.symbolic) >= self._max_refs:
            raise GitFormatError(f"repository has more than {self._max_refs} refs")


def _follow(name: str, table: _RefTable, hops: int) -> Oid | None:
    """Resolve ``name`` to an object id, counting every symbolic ref traversed.

    Args:
        name: Ref to resolve.
        table: Ref values to resolve against.
        hops: Symbolic refs already traversed to reach ``name``. ``HEAD``
            counts as one, so ``HEAD`` pointing at a symbolic branch starts at 1.

    Returns:
        The object id, or ``None`` if the chain ends at a missing ref.

    Raises:
        GitFormatError: If the chain traverses more than five symbolic refs.
    """
    while True:
        oid = table.direct.get(name)
        if oid is not None:
            return oid
        target = table.symbolic.get(name)
        if target is None:
            return None
        hops += 1
        if hops > _MAX_SYMREF_DEPTH:
            raise GitFormatError(f"symbolic ref chain is longer than {_MAX_SYMREF_DEPTH} levels")
        name = target


def _load_packed_refs(root: Path, limits: Limits, table: _RefTable) -> None:
    """Add the entries of ``packed-refs`` to ``table``.

    Raises:
        GitFormatError: If the file is oversized or malformed.
    """
    # A ref takes at most two lines: its own line and one peel line.
    cap = 2 * _MAX_PACKED_LINE * (limits.max_ref_count + 1)
    raw = _read_contained(root, root / "packed-refs", cap)
    if raw is None:
        return
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise GitFormatError("packed-refs is not valid UTF-8") from exc

    current: str | None = None
    after_ref = False
    for line in text.split("\n"):
        if not line or line.startswith("#"):
            continue
        if len(line) > _MAX_PACKED_LINE:
            raise GitFormatError("packed-refs line is too long")
        if line.startswith("^"):
            if not after_ref:
                raise GitFormatError("packed-refs peel line does not follow a ref")
            peeled = line[1:]
            if not is_oid(peeled):
                raise GitFormatError("malformed peeled object id in packed-refs")
            if current is not None:
                table.set_peeled(current, peeled)
            after_ref = False
            continue
        oid, space, name = line.partition(" ")
        if not space or not is_oid(oid):
            raise GitFormatError("malformed line in packed-refs")
        current = name if is_valid_ref_name(name) else None
        after_ref = True
        if current is not None:
            table.set_direct(current, oid)


def _load_loose_refs(root: Path, table: _RefTable, max_entries: int) -> None:
    """Add the loose refs under ``refs/`` to ``table``.

    Raises:
        GitFormatError: If a valid ref file is malformed or oversized, or the
            walk of ``refs/`` is unreadable or visits too many entries.
    """
    for name, path in _loose_ref_files(root, max_entries):
        if not is_valid_ref_name(name):
            continue
        raw = _read_contained(root, path, _MAX_REF_FILE_BYTES)
        if raw is None:
            continue
        value = _parse_ref_value(raw)
        if isinstance(value, _Symref):
            table.set_symbolic(name, value.target)
        else:
            table.set_direct(name, value)


def _loose_ref_files(root: Path, max_entries: int) -> Iterator[tuple[str, Path]]:
    """Yield ``(full name, path)`` for every entry under ``refs/``.

    Directories are walked without following symlinks. Symlinked files are
    yielded and must be checked by the caller. A missing directory is skipped;
    any other failure to list one is an error.

    Args:
        root: Resolved git directory.
        max_entries: Largest number of directory entries visited, counting
            files and directories alike and including ones that are skipped later.

    Raises:
        GitFormatError: If a directory cannot be listed, or more than
            ``max_entries`` entries are visited.
    """
    pending: list[tuple[str, Path]] = [("refs", root / "refs")]
    visited = 0
    while pending:
        prefix, directory = pending.pop()
        try:
            with os.scandir(directory) as iterator:
                # Reading one entry past the budget is enough to prove it is exceeded,
                # so no directory is ever materialised beyond that point.
                budget = itertools.islice(iterator, max_entries - visited + 1)
                listing = [
                    (entry.name, Path(entry.path), entry.is_dir(follow_symlinks=False))
                    for entry in budget
                ]
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as exc:
            raise GitFormatError(f"cannot list {prefix}") from exc
        visited += len(listing)
        if visited > max_entries:
            raise GitFormatError(f"refs/ holds more than {max_entries} entries")
        listing.sort(key=lambda item: item[0])
        for name, path, is_dir in listing:
            full = f"{prefix}/{name}"
            if is_dir:
                pending.append((full, path))
            else:
                yield full, path


def _read_contained(root: Path, path: Path, limit: int) -> bytes | None:
    """Read a regular file if it resolves inside ``root``.

    The file type is checked with ``stat`` before the file is opened, so a FIFO
    or device cannot block the reader.

    Returns:
        The file contents, or ``None`` if the file is missing, unreadable, or
        resolves outside ``root``.

    Raises:
        GitFormatError: If the file exists but is not a regular file, or is
            larger than ``limit`` bytes.
    """
    try:
        real = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if not real.is_relative_to(root):
        return None
    try:
        mode = os.stat(real).st_mode
    except OSError:
        return None
    if not stat.S_ISREG(mode):
        raise GitFormatError(f"{path.name} is not a regular file")
    try:
        with real.open("rb") as handle:
            data = handle.read(limit + 1)
    except OSError:
        return None
    if len(data) > limit:
        raise GitFormatError(f"{path.name} is larger than {limit} bytes")
    return data


def _parse_ref_value(raw: bytes) -> Oid | _Symref:
    """Parse the content of a loose ref or ``HEAD``.

    Raises:
        GitFormatError: If the content is neither an object id nor a symbolic
            ref with a valid target.
    """
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError as exc:
        raise GitFormatError("ref file is not ASCII") from exc
    body = text.removesuffix("\n")
    if body.startswith(_SYMREF_PREFIX):
        target = body[len(_SYMREF_PREFIX) :]
        if not is_valid_ref_name(target):
            raise GitFormatError("symbolic ref has an invalid target name")
        return _Symref(target)
    if not is_oid(body):
        raise GitFormatError("ref file holds neither an object id nor a symbolic ref")
    return body
