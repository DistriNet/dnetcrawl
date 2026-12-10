import collections
import json
import pathlib
import types
from typing import Any, Self

import gridfs
import pymongo
import pytest

from dnetcrawl import Command, Entry, File
from dnetcrawl.engines import Output, Result
from dnetcrawl.engines.cdp import CDPEngine
from dnetcrawl.engines.cdp.engine import Timings
from dnetcrawl.engines.cdp.scripts.network.get_cookies import GetCookies
from dnetcrawl.engines.cdp.scripts.network.get_requests import (
    GetRequests,
    Hop,
    Request,
    Response,
)
from dnetcrawl.engines.cdp.scripts.page.take_screenshot import TakeScreenshot
from dnetcrawl.file import FileReference
from dnetcrawl.stores import Record, to_document
from dnetcrawl.stores.localfs import LocalFSStore
from dnetcrawl.stores.mongodb import MongoDBStore

TIMINGS: Timings = {"navigate": 0.5, "load": 1, "finished": 2, "exit": 3}
SCREENSHOT = File("screenshot.png", content=b"\x89PNG")
SCREENSHOT_HASH = SCREENSHOT.hash()
REDIRECT: Response = {
    "url": "http://a.test",
    "status": 301,
    "mime_type": "text/html",
    "remote_ip_address": None,
    "protocol": None,
    "timestamp": 2.0,
    "headers": {"location": "https://a.test"},
    "extra_headers": None,
    "body": None,
}
FIRST_HOP: Hop = {
    "url": "http://a.test",
    "method": "GET",
    "type": "Document",
    "frame_id": "f",
    "initiator": {"type": "other"},
    "timestamp": 1.0,
    "wall_time": 1.0,
    "third_party": False,
    "post_data": None,
    "headers": {},
    "extra_headers": {"cookie": "a=1"},
    "response": REDIRECT,
}
REQUEST: Request = {
    "id": "r",
    "target": "t",
    "hops": [
        FIRST_HOP,
        {
            **FIRST_HOP,
            "url": "https://a.test",
            "timestamp": 2.0,
            "extra_headers": None,
            "response": None,
        },
    ],
    "finished": False,
    "error": {
        "error_text": "net::ERR_ABORTED",
        "canceled": True,
        "blocked_reason": None,
    },
}
COMMAND = Command(Entry("https://a.test"), id="c")


def cdp_result() -> Result:
    return Result(
        Output(CDPEngine, {"timings": TIMINGS}),
        {
            # Never finishes by itself, but collected requests.
            "GetRequests": Output(GetRequests, [REQUEST], finished=False),
            "TakeScreenshot": Output(
                TakeScreenshot, {"viewport": SCREENSHOT, "full_page": None}
            ),
            "GetCookies": Output(GetCookies, error="no page", finished=False),
        },
    )


def test_result_is_stored_as_engine_and_scripts() -> None:
    document, files = to_document(cdp_result())

    assert document == {
        "engine": {
            "data": {"timings": TIMINGS},
            "error": None,
            "finished": True,
        },
        "script:GetRequests": {
            "data": [REQUEST],
            "error": None,
            "finished": False,
        },
        "script:TakeScreenshot": {
            "data": {
                "viewport": {"name": "screenshot.png", "hash": SCREENSHOT_HASH},
                "full_page": None,
            },
            "error": None,
            "finished": True,
        },
        "script:GetCookies": {
            "data": None,
            "error": "no page",
            "finished": False,
        },
    }
    assert files == {SCREENSHOT_HASH: SCREENSHOT}


def test_record_has_an_error_only_when_it_failed() -> None:
    document, _ = to_document(Record(COMMAND, None).document())
    failed, _ = to_document(Record(COMMAND, None, "failed").document())

    assert isinstance(document, dict)
    assert "error" not in document
    assert failed == {**document, "error": "failed"}


def test_unknown_value_cant_be_stored() -> None:
    with pytest.raises(TypeError, match="Can't store a set"):
        to_document({"links": {"https://a.test"}})


async def test_local_store_keeps_each_file_once(tmp_path: pathlib.Path) -> None:
    store = LocalFSStore(tmp_path / "results.jsonl")

    await store.store(Record(COMMAND, cdp_result()))
    await store.store(Record(COMMAND, cdp_result()))

    files = tmp_path / "results.jsonl.files"
    assert [f.name for f in files.iterdir()] == [SCREENSHOT_HASH]
    lines = (tmp_path / "results.jsonl").read_text().splitlines()
    assert len(lines) == 2


async def test_local_store_result_parses_back(tmp_path: pathlib.Path) -> None:
    store = LocalFSStore(tmp_path / "results.jsonl")
    await store.store(Record(COMMAND, cdp_result()))
    [line] = (tmp_path / "results.jsonl").read_text().splitlines()

    def read(reference: FileReference) -> File:
        path = tmp_path / "results.jsonl.files" / reference["hash"]
        return File(reference["name"], path=path)

    parsed = CDPEngine.parse_result(json.loads(line)["result"], read)

    screenshots = parsed.get(TakeScreenshot)
    assert screenshots is not None
    assert screenshots.data is not None
    viewport = screenshots.data["viewport"]
    assert viewport is not None
    assert viewport.read_bytes() == b"\x89PNG"
    assert screenshots.data["full_page"] is None
    assert parsed.get(CDPEngine) == cdp_result().get(CDPEngine)
    assert parsed.get(GetRequests) == cdp_result().get(GetRequests)


class FakeMongo:
    """What pymongo and GridFS would keep, without MongoDB."""

    def __init__(self) -> None:
        self.documents: list[Any] = []
        self.files: dict[str, tuple[int, bytes]] = {}


@pytest.fixture
def mongo(monkeypatch: pytest.MonkeyPatch) -> FakeMongo:
    kept = FakeMongo()

    class Collection:
        def create_index(self, *args: object, **kwargs: object) -> None:
            pass

        async def insert_one(self, document: Any) -> Any:
            kept.documents.append(document)
            return types.SimpleNamespace(inserted_id=len(kept.documents))

    class Client:
        def __init__(self, url: str) -> None:
            pass

        def __class_getitem__(cls, _: object) -> type[Self]:
            return cls

        def __getitem__(self, name: str) -> Any:
            return collections.defaultdict(Collection)

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_: object) -> None:
            pass

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_: object) -> None:
            pass

    class GridFS:
        def __init__(self, *_: object) -> None:
            pass

        async def find_one(self, query: dict[str, str]) -> Any:
            if found := kept.files.get(query["metadata.hash"]):
                return types.SimpleNamespace(_id=found[0])
            return None

        async def put(
            self, content: bytes, filename: str, metadata: dict[str, str]
        ) -> int:
            kept.files[metadata["hash"]] = (len(kept.files) + 1, content)
            return len(kept.files)

    monkeypatch.setattr(pymongo, "MongoClient", Client)
    monkeypatch.setattr(pymongo, "AsyncMongoClient", Client)
    monkeypatch.setattr(gridfs, "AsyncGridFS", GridFS)
    return kept


async def test_mongodb_store_keeps_each_file_once(mongo: FakeMongo) -> None:
    store = MongoDBStore("mongodb://test", "db", "results")

    await store.store(Record(COMMAND, cdp_result()))
    await store.store(Record(COMMAND, cdp_result()))

    assert mongo.files == {SCREENSHOT_HASH: (1, b"\x89PNG")}
    expected, _ = to_document(Record(COMMAND, cdp_result()).document())
    assert mongo.documents == [expected, expected]
