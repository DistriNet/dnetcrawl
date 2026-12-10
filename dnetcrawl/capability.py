from abc import ABC, abstractmethod
from collections.abc import Iterable
from typing import final, overload


class Capability:
    """Plain data on how a running carrier can be used."""


class CapabilityError(Exception):
    pass


class CapabilityCarrier(ABC):
    """Has capabilities; users ask for the kinds they support, in order of
    preference."""

    @abstractmethod
    def _capabilities(self) -> Iterable[Capability]:
        """The capabilities it has now."""

    @overload
    def capability[A: Capability](self, kind: type[A]) -> A: ...

    @overload
    def capability[A: Capability, B: Capability](
        self, kind: type[A], fallback: type[B]
    ) -> A | B: ...

    @final
    def capability(
        self, kind: type[Capability], fallback: type[Capability] | None = None
    ) -> Capability:
        """Its capability of `kind`, or else of `fallback`."""
        kinds = [kind] if fallback is None else [kind, fallback]
        capabilities = list(self._capabilities())
        for wanted in kinds:
            found = [c for c in capabilities if isinstance(c, wanted)]
            if len(found) > 1:
                raise CapabilityError(
                    f"'{type(self).__name__}' has {len(found)} {wanted.__name__}, expected 1"
                )
            if found:
                return found[0]
        names = " or ".join(wanted.__name__ for wanted in kinds)
        raise CapabilityError(f"'{type(self).__name__}' has no {names}")
