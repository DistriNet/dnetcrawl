import dataclasses
import re
from collections.abc import Callable, Collection, Mapping
from contextvars import ContextVar
from typing import Any, get_args, get_origin, get_type_hints, is_typeddict

import attrs
from cattrs import Converter, transform_error
from cattrs.errors import BaseValidationError
from cattrs.gen.typeddicts import make_dict_structure_fn
from cattrs.v import format_exception


class ParseError(ValueError):
    """The data doesn't match the type."""


def parse[T](data: Any, cls: type[T]) -> T:
    """Parses `data` into `cls`; raises `ParseError` listing every problem."""
    return _structure(converter, data, cls)


def parse_camel_case[T](data: Any, cls: type[T]) -> T:
    """Parses JSON from a JavaScript API into `cls`, like `parse`, but
    leniently: camelCase keys fill the snake_case keys of its `TypedDict`s,
    keys they don't have are dropped, and a missing key that may be None is
    None."""
    return _structure(_camel_case_converter, data, cls)


def _structure[T](converter: Converter, data: Any, cls: type[T]) -> T:
    if _has_fields(cls) and isinstance(data, cls):
        return data  # Already parsed.
    try:
        return converter.structure(data, cls)
    except BaseValidationError as e:
        raise ParseError(
            "; ".join(transform_error(e, format_exception=_format))
        ) from e
    except (TypeError, ValueError) as e:
        # Raised directly only when `data` itself has the wrong type; inside a
        # class, cattrs collects them in a `BaseValidationError`.
        raise ParseError(str(e)) from e


def _format(exc: BaseException, t: type | None) -> str:
    # cattrs drops the message of a `ValueError` raised while creating the
    # class.
    if t is None and isinstance(exc, ValueError):
        return f"invalid value ({exc})"
    return format_exception(exc, t)


def _name(t: Any) -> str:
    # Unions such as `int | None` have no `__name__`.
    return str(getattr(t, "__name__", t))


def _has_fields(t: Any) -> bool:
    return isinstance(t, type) and bool(
        dataclasses.is_dataclass(t) or attrs.has(t)
    )


# By default cattrs converts instead of validating: `"false"` becomes `True`
# for a `bool`. The hooks below first check that the value already has the
# right type (an `int` is fine for a `float`).
type _Hook = Callable[[Any, Any], Any]


def _type_checked(accepted: tuple[type, ...], structure: _Hook) -> _Hook:
    def hook(value: Any, target: Any) -> Any:
        is_bool = isinstance(value, bool)  # Also an `int`.
        if not isinstance(value, accepted) or (
            is_bool and bool not in accepted
        ):
            raise TypeError(
                f"expected {_name(target)}, got {type(value).__name__}"
            )
        return structure(value, target)

    return hook


def _accepted_containers(t: Any) -> tuple[type, ...] | None:
    origin = get_origin(t) or t
    if not isinstance(origin, type):
        return None
    if issubclass(origin, Mapping) or _has_fields(origin):
        return (Mapping,)
    if issubclass(origin, Collection) and not issubclass(origin, str | bytes):
        return (list, tuple, set, frozenset)
    return None


def _validating(converter: Converter) -> Converter:
    """`converter`, with the type checks above."""
    for cls, accepted in [
        (bool, (bool,)),
        (int, (int,)),
        (float, (int, float)),
        (str, (str,)),
        (bytes, (bytes,)),
    ]:
        # Calls the target, so subclasses still check the value.
        converter.register_structure_hook(
            cls, _type_checked(accepted, lambda v, target: target(v))
        )

    # Any value is an `object`, kept as is.
    converter.register_structure_hook_func(
        lambda t: t is object, lambda v, _: v
    )

    # Types whose hook is being created: skipped by the check below, so the
    # factory gets the converter's own hook for them.
    creating: ContextVar[frozenset[Any]] = ContextVar(
        "creating", default=frozenset()
    )

    def container_hook(t: Any) -> _Hook:
        token = creating.set(creating.get() | {t})
        try:
            structure = converter.get_structure_hook(t, cache_result=False)
        finally:
            creating.reset(token)
        return _type_checked(_accepted_containers(t) or (), structure)

    converter.register_structure_hook_factory(
        lambda t: t not in creating.get()
        and _accepted_containers(t) is not None,
        container_hook,
    )
    return converter


converter = _validating(Converter(forbid_extra_keys=True))


def _snake_case(key: str) -> str:
    # `remoteIPAddress` -> `remote_ip_address`.
    return re.sub(
        r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", key
    ).lower()


def _with_camel_case_keys(converter: Converter) -> Converter:
    """`converter`, filling `TypedDict`s as `parse_camel_case` does."""

    def typed_dict_hook(t: Any) -> _Hook:
        hints = get_type_hints(t)
        optional = [k for k, h in hints.items() if type(None) in get_args(h)]
        structure = make_dict_structure_fn(t, converter)

        def hook(value: Mapping[str, Any], _: Any) -> Any:
            data = {
                key: v
                for k, v in value.items()
                if (key := _snake_case(k)) in hints
            }
            for key in optional:
                data.setdefault(key, None)
            return structure(data, t)

        return hook

    converter.register_structure_hook_factory(is_typeddict, typed_dict_hook)
    return converter


# The type checks wrap the `TypedDict` hook, so they come after it.
_camel_case_converter = _validating(_with_camel_case_keys(Converter()))
