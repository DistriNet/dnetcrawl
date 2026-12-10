"""The shared cattrs converter validates instead of converting."""

import dataclasses
import enum
from typing import Any, TypedDict

import pytest

from dnetcrawl.utils.parsing import ParseError, parse, parse_camel_case


class Color(enum.IntEnum):
    RED = 1


@dataclasses.dataclass
class Options:
    name: str
    flags: list[str] = dataclasses.field(default_factory=list)


@pytest.mark.parametrize(
    ("value", "cls", "expected"),
    [
        (True, bool, True),
        (3, int, 3),
        (2, float, 2.0),  # An `int` is fine where a `float` is expected.
        (1.5, float, 1.5),
        ("a", str, "a"),
        (1, Color, Color.RED),
        (["a"], list[str], ["a"]),
        ([1, 2], tuple[int, int], (1, 2)),
        ({"a": ["b"]}, dict[str, list[str]], {"a": ["b"]}),
        (None, int | None, None),
    ],
)
def test_accepts_values_of_the_right_type(
    value: Any, cls: Any, expected: Any
) -> None:
    result = parse(value, cls)

    assert result == expected
    assert type(result) is type(expected)


@pytest.mark.parametrize(
    ("value", "cls"),
    [
        ("false", bool),
        (1, bool),
        (None, bool),
        (True, int),
        (1.9, int),
        ("3", int),
        ("1.5", float),
        (True, float),
        (1, str),
        (None, str),
        ("abc", bytes),
        (2, Color),
        ("abc", list[str]),
        ({"a": 1}, list[str]),
        (["1"], list[int]),
        ("12", tuple[int, int]),
        ([["a", "b"]], dict[str, str]),
        ({"a": "b"}, dict[str, list[str]]),
        ("1", float | None),
        (None, Options),
        (["x"], Options),
        ({"name": "x", "typo": 1}, Options),
    ],
)
def test_rejects_values_of_the_wrong_type(value: Any, cls: Any) -> None:
    with pytest.raises(ParseError):
        parse(value, cls)


def test_error_lists_every_problem_with_its_field() -> None:
    with pytest.raises(ParseError) as error:
        parse({"name": 1, "flags": ["a", 2]}, Options)

    assert str(error.value) == (
        "invalid value for type, expected str @ $.name; "
        "invalid value for type, expected str @ $.flags[1]"
    )


def test_returns_already_parsed_config_as_is() -> None:
    options = Options(name="x")

    assert parse(options, Options) is options


@dataclasses.dataclass
class Port:
    number: int

    def __post_init__(self) -> None:
        if self.number < 0:
            raise ValueError("negative port")


def test_error_keeps_message_of_class_value_error() -> None:
    with pytest.raises(
        ParseError, match=r"invalid value \(negative port\) @ \$"
    ):
        parse({"number": -1}, Port)


class Certificate(TypedDict):
    subject_name: str


class Response(TypedDict):
    status: int
    remote_ip_address: str | None
    headers: dict[str, str]
    certificates: list[Certificate]


def test_camel_case_keys_fill_snake_case_keys() -> None:
    data = {
        "status": 200,
        "remoteIPAddress": "1.2.3.4",
        "headers": {"Content-Type": "text/html"},
        "certificates": [{"subjectName": "a.test"}],
    }

    assert parse_camel_case(data, Response) == {
        "status": 200,
        "remote_ip_address": "1.2.3.4",
        # Only keys of a `TypedDict` change.
        "headers": {"Content-Type": "text/html"},
        "certificates": [{"subject_name": "a.test"}],
    }


def test_camel_case_drops_unknown_keys_and_misses_optional_ones() -> None:
    data = {"status": 200, "fromDiskCache": False, "headers": {}}

    assert parse_camel_case({**data, "certificates": []}, Response) == {
        "status": 200,
        "remote_ip_address": None,
        "headers": {},
        "certificates": [],
    }


def test_camel_case_still_checks_required_keys_and_types() -> None:
    with pytest.raises(ParseError) as error:
        parse_camel_case({"status": "200", "headers": {}}, Response)

    assert str(error.value) == (
        "invalid value for type, expected int @ $.status; "
        "required field missing @ $.certificates"
    )
