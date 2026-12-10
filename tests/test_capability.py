"""Finding a `CapabilityCarrier`'s capability by kind."""

import dataclasses
from collections.abc import Iterable

import pytest

from dnetcrawl import Capability, CapabilityCarrier, CapabilityError
from dnetcrawl.browsers.capability import ChromiumDebugPort


@dataclasses.dataclass(frozen=True)
class OtherCapability(Capability):
    pass


def debug_port(port: int) -> ChromiumDebugPort:
    return ChromiumDebugPort("localhost", port, f"ws://localhost:{port}/x")


@dataclasses.dataclass
class FakeCarrier(CapabilityCarrier):
    values: tuple[Capability, ...]

    def _capabilities(self) -> Iterable[Capability]:
        return self.values


def test_capability_returns_the_kind() -> None:
    carrier = FakeCarrier((debug_port(1234),))

    assert carrier.capability(ChromiumDebugPort).port == 1234


def test_capability_falls_back() -> None:
    carrier = FakeCarrier((debug_port(1234),))

    capability = carrier.capability(OtherCapability, ChromiumDebugPort)

    assert capability == debug_port(1234)


def test_missing_capability_raises() -> None:
    with pytest.raises(
        CapabilityError,
        match="'FakeCarrier' has no ChromiumDebugPort or OtherCapability",
    ):
        FakeCarrier(()).capability(ChromiumDebugPort, OtherCapability)


def test_capability_must_exist_once() -> None:
    carrier = FakeCarrier((debug_port(1), debug_port(2)))

    with pytest.raises(
        CapabilityError, match="has 2 ChromiumDebugPort, expected 1"
    ):
        carrier.capability(ChromiumDebugPort)
