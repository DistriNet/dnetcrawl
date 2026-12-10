import json
import logging
from pathlib import Path

from dnetcrawl.stores.base import Record, Store, to_document

log = logging.getLogger(__name__)


class LocalFSStore(Store):
    """Appends each record to `path` as a line of JSON, and keeps its files
    in `files_dir` (default `<path>.files`), named by hash."""

    def __init__(self, path: Path, files_dir: Path | None = None):
        existed = path.exists()
        if existed:
            assert path.is_file(), "Path is not a file"
            path.open("w").close()
        self._path = path
        # Not cleared: files are named by hash.
        self._files_dir = files_dir or path.with_name(f"{path.name}.files")
        log.info(
            "Storing results in a file",
            extra={
                "path": str(path),
                "files": str(self._files_dir),
                "cleared": existed,
            },
        )

    async def store(self, record: Record) -> None:
        document, files = to_document(record.document())
        for file_hash, file in files.items():
            target = self._files_dir / file_hash
            if target.exists():
                continue
            self._files_dir.mkdir(parents=True, exist_ok=True)
            # Renamed once written, so a crash leaves no partial file.
            partial = target.with_suffix(".partial")
            partial.write_bytes(file.read_bytes())
            partial.replace(target)
        with self._path.open("a") as out:
            json.dump(document, out)
            out.write("\n")
