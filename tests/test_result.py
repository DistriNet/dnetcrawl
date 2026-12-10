import json
from typing import Any, TypedDict, assert_type

import pytest

from dnetcrawl import File
from dnetcrawl.engines import Output, Producer, Result, ResultError
from dnetcrawl.stores import to_document


class Timings(TypedDict):
    navigate: float


class Engine(Producer[Timings]):
    pass


class Links(Producer[list[str]]):
    pass


class MoreLinks(Links):
    pass


class Requests(Producer[list[str]]):
    pass


class Screenshots(Producer[list[File]]):
    pass


TIMINGS: Timings = {"navigate": 0.5}
ENGINE = Output(Engine, TIMINGS)

SCRIPTS: dict[str, type[Producer[Any]]] = {
    "Links": Links,
    "Requests": Requests,
    "Screenshots": Screenshots,
}


def test_get_returns_the_part_of_the_producer() -> None:
    links = Output(Links, ["https://a.test"])
    result = Result(ENGINE, {"Links": links, "Requests": Output(Requests, [])})

    assert_type(result.get(Links), Output[list[str]] | None)
    assert result.get(Links) is links
    assert result.get(Engine) is ENGINE


def test_get_returns_none_when_the_producer_didnt_run() -> None:
    assert Result(ENGINE, {"Requests": Output(Requests, [])}).get(Links) is None


def test_get_returns_a_failed_or_partial_part() -> None:
    failed = Output(Links, error="no page")
    partial = Output(Requests, ["https://a.test"], finished=False)
    result = Result(ENGINE, {"Links": failed, "Requests": partial})

    assert result.get(Links) is failed
    assert result.get(Requests) is partial


def test_get_matches_subclasses() -> None:
    more = Output(MoreLinks, ["https://a.test"])

    assert Result(ENGINE, {"MoreLinks": more}).get(Links) is more


def test_get_fails_for_two_parts_of_a_producer() -> None:
    result = Result(
        ENGINE, {"Links": Output(Links), "MoreLinks": Output(MoreLinks)}
    )

    with pytest.raises(ResultError, match="script:Links, script:MoreLinks"):
        result.get(Links)


def stored(result: Result) -> tuple[Any, dict[str, File]]:
    """`result` as stores keep it, and its files by hash."""
    document, files = to_document(result)
    return json.loads(json.dumps(document)), files


def test_result_is_stored_as_engine_and_scripts() -> None:
    result = Result(ENGINE, {"Links": Output(Links, ["https://a.test"])})

    assert stored(result)[0] == {
        "engine": {"data": TIMINGS, "error": None, "finished": True},
        "script:Links": {
            "data": ["https://a.test"],
            "error": None,
            "finished": True,
        },
    }


def test_stored_result_parses_back() -> None:
    result = Result(
        ENGINE,
        {
            "Links": Output(Links, ["https://a.test"]),
            "Requests": Output(Requests, error="no page", finished=False),
            "Screenshots": Output(Screenshots, [File("a.png", b"\x89PNG")]),
        },
    )
    document, files = stored(result)

    parsed = Result.parse(
        document,
        Engine,
        SCRIPTS.__getitem__,
        lambda reference: files[reference["hash"]],
    )

    assert parsed.engine == result.engine
    assert parsed.scripts == result.scripts


def test_files_cant_be_read_without_a_way_to() -> None:
    result = Result(
        ENGINE,
        {"Screenshots": Output(Screenshots, [File("a.png", b"\x89PNG")])},
    )

    with pytest.raises(ResultError, match=r"a\.png"):
        Result.parse(stored(result)[0], Engine, SCRIPTS.__getitem__)


ENGINE_DOCUMENT = {"data": TIMINGS, "error": None, "finished": True}


@pytest.mark.parametrize(
    ("document", "error"),
    [
        ({}, "No output 'engine'"),
        (
            {"engine": ENGINE_DOCUMENT, "Links": ENGINE_DOCUMENT},
            "Unknown output 'Links'",
        ),
        # An output's data of the wrong type.
        (
            {"engine": {"data": {}, "error": None, "finished": True}},
            "Invalid result document",
        ),
        (
            {
                "engine": ENGINE_DOCUMENT,
                "script:Links": {"data": [1], "error": None, "finished": True},
            },
            "Invalid result document",
        ),
        # Not an output.
        (
            {"engine": ENGINE_DOCUMENT, "script:Links": ["https://a.test"]},
            "Invalid result document",
        ),
        (
            {
                "engine": ENGINE_DOCUMENT,
                "script:Links": {"data": None, "error": None},
            },
            "Invalid result document",
        ),
    ],
)
def test_document_that_doesnt_match_its_types_raises(
    document: dict[str, Any], error: str
) -> None:
    with pytest.raises(ResultError, match=error):
        Result.parse(document, Engine, SCRIPTS.__getitem__)
