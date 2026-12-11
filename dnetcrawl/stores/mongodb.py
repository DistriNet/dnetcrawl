import logging
from typing import Any

from dnetcrawl.utils.extras import MissingExtraError

try:
    import gridfs
    import pymongo
except ImportError as e:
    raise MissingExtraError(__name__, "mongodb") from e

from dnetcrawl.file import File
from dnetcrawl.log.context import add_event_fields
from dnetcrawl.stores.base import Record, Store, to_document

log = logging.getLogger(__name__)


class MongoDBStore(Store):
    def __init__(self, url: str, db: str, collection: str):
        self.url = url
        self.db = db
        self.collection = collection
        self._files_prefix = "_files"

        with pymongo.MongoClient[Any](self.url) as client:
            mongo_db = client[self.db]
            coll = mongo_db[self.collection]
            coll.create_index([("command.entry.content", pymongo.ASCENDING)])
            coll.create_index([("error", pymongo.ASCENDING)], sparse=True)
            mongo_db[f"{self._files_prefix}.files"].create_index(
                [("metadata.hash", pymongo.ASCENDING)]
            )
        # Not the URL: it may hold credentials.
        log.info(
            "Storing results in MongoDB",
            extra={"database": db, "collection": collection},
        )

    async def store(self, record: Record) -> None:
        async with pymongo.AsyncMongoClient[Any](self.url) as client:
            mongo_db = client[self.db]
            gfs = gridfs.AsyncGridFS(mongo_db, self._files_prefix)
            document = await self._document(record, gfs)
            res = await mongo_db[self.collection].insert_one(document)
            add_event_fields("mongodb", result_id=str(res.inserted_id))

    async def _document(
        self, record: Record, gfs: gridfs.AsyncGridFS
    ) -> object:
        """`record` as stored, once the files it holds are."""
        document, files = to_document(record.document())
        for file in files.values():
            await self._store_file(gfs, file)
        return document

    async def _store_file(self, gfs: gridfs.AsyncGridFS, file: File) -> Any:
        """Its id in GridFS, storing it unless already there."""
        existing = await gfs.find_one({"metadata.hash": file.hash()})
        if existing is not None:
            file_id = existing._id  # noqa: SLF001 (MongoDB document id field)
        else:
            file_id = await gfs.put(
                file.read_bytes(),
                filename=file.name,
                metadata={"hash": file.hash()},
            )
        log.debug(
            "Stored file",
            extra={
                "file_name": file.name,
                "file_hash": file.hash(),
                "file_id": str(file_id),
                "deduplicated": existing is not None,
            },
        )
        return file_id
