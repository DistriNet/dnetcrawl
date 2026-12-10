import typing
from typing import Any


def type_arguments(
    cls: type[Any], base: type[Any], params: dict[Any, Any] | None = None
) -> tuple[Any, ...] | None:
    """The type arguments `cls` gives the generic `base`; None when it doesn't
    subclass `base`.

    Follows generic bases in between, with `params` their type parameters so
    far. An argument left open stays a type parameter.
    """
    for orig in cls.__dict__.get("__orig_bases__", cls.__bases__):
        origin = typing.get_origin(orig) or orig
        if not (isinstance(origin, type) and issubclass(origin, base)):
            continue
        args = tuple((params or {}).get(a, a) for a in typing.get_args(orig))
        if origin is base:
            return args
        given = dict(zip(origin.__type_params__, args, strict=False))
        if (found := type_arguments(origin, base, given)) is not None:
            return found
    return None
