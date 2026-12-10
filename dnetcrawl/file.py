import dataclasses
import hashlib
from pathlib import Path
from typing import TypedDict


class FileReference(TypedDict):
    """A file in a stored document. Stores keep the contents apart, once per
    hash."""

    name: str
    hash: str


@dataclasses.dataclass
class File:
    """A file in a visit's result."""

    name: str
    content: bytes | None = None
    path: Path | None = None
    _hash: str | None = dataclasses.field(
        default=None, init=False, repr=False, compare=False
    )

    def read_bytes(self) -> bytes:
        if self.content is not None:
            return self.content
        if self.path is not None:
            return self.path.read_bytes()
        raise ValueError("Invalid file. Neither `content` or `path` are set.")

    def hash(self) -> str:
        if self._hash is None:
            self._hash = hashlib.sha256(self.read_bytes()).hexdigest()
        return self._hash

    def reference(self) -> FileReference:
        return {"name": self.name, "hash": self.hash()}
