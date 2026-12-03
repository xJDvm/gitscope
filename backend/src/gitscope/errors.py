"""Exception types raised when repository data is malformed or missing."""


class GitFormatError(Exception):
    """Raised for any malformed repository data.

    Attributes:
        message: Human-readable description of the problem.
        oid: Hex object id the problem was found in, if known.
        offset: Byte offset within the file or pack, if known.
    """

    def __init__(self, message: str, *, oid: str | None = None, offset: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.oid = oid
        self.offset = offset


class ObjectNotFound(GitFormatError):
    """Raised when a requested object id is absent from the object store."""
