import dataclasses
import importlib
import inspect
import logging
import pkgutil
import typing
from collections.abc import Callable
from types import ModuleType
from typing import Any, Protocol, cast, final

from dnetcrawl.utils.extras import MissingExtraError
from dnetcrawl.utils.generics import type_arguments
from dnetcrawl.utils.parsing import ParseError, parse

log = logging.getLogger(__name__)

# Config before it is parsed.
type RawConfig = dict[str, Any] | None


class RegistryError(Exception):
    """Invalid registration, unknown name or invalid config."""


class Configured[C]:
    """Takes a `C` as config, stored as `self.config`.

    A registry reads `C` from this base, so registering needs no config
    class. Subclasses can't define `__init__`: extra state goes in class
    defaults, or is set on start.
    """

    @final
    def __init__(self, config: C) -> None:
        self.config = config


class ClassDecorator(Protocol):
    """Returns the class unchanged, so it keeps its own type."""

    def __call__[C: type[Any]](self, cls: C, /) -> C: ...


@dataclasses.dataclass(frozen=True)
class _Registration[T]:
    cls: type[T]
    config: type[Any] | None


class Registry[T, D = ClassDecorator]:
    """Classes of one kind by name, created from raw config. Each kind has its
    own registry, next to its base class."""

    def __init__(self, base: type[T], kind: str) -> None:
        self.base = base
        self.kind = kind
        self._registrations: dict[str, _Registration[T]] = {}

    def register(self, name: str, config: type[Any] | None = None) -> D:
        """Class decorator: registers the class as `name`, created with its
        parsed `config` or without arguments. `config` defaults to the `C` of
        a `Configured[C]` base.

        Type checkers can't check the class against the registry, so a wrong
        class fails here, on import.
        """

        def decorator[C: type[Any]](cls: C) -> C:
            self._add(name, cls, config)
            return cls

        return cast(D, decorator)

    def _add(self, name: str, cls: type[Any], config: type[Any] | None) -> None:
        if name in self._registrations:
            raise RegistryError(f"{self.kind} '{name}' is registered twice.")
        if not issubclass(cls, self.base):
            raise RegistryError(
                f"'{cls.__name__}' is not a '{self.base.__name__}'."
            )
        if inspect.isabstract(cls):
            raise RegistryError(f"'{cls.__name__}' is abstract.")
        config = config or _config_class(cls)
        _check_takes_config(cls, config)
        log.debug(
            "Registered plugin",
            extra={"kind": self.kind, "plugin": name, "cls": cls.__name__},
        )
        self._registrations[name] = _Registration(cls, config)

    def cls(self, name: str) -> type[T]:
        """The class registered as `name`."""
        return self._registration(name).cls

    def create(self, name: str, config: Any = None) -> T:
        """Creates `name` with `config`: raw data, or an already parsed config."""
        registration = self._registration(name)
        if registration.config is None:
            if config is not None and config != {}:
                raise RegistryError(
                    f"{self.kind} '{name}' takes no config, got: {config!r}"
                )
            return registration.cls()
        try:
            # No config means only defaults.
            parsed = parse(
                {} if config is None else config, registration.config
            )
        except ParseError as e:
            raise RegistryError(
                f"Invalid config for {self.kind} '{name}': {e}"
            ) from e
        log.debug(
            "Created plugin",
            extra={"kind": self.kind, "plugin": name, "config": parsed},
        )
        # `_add` checked that it takes its config.
        cls = cast("Callable[[Any], T]", registration.cls)
        return cls(parsed)

    def _registration(self, name: str) -> _Registration[T]:
        registration = self._registrations.get(name)
        if registration is None:
            known = ", ".join(sorted(self._registrations)) or "none"
            raise RegistryError(
                f"Unknown {self.kind} '{name}' (registered: {known})."
            )
        return registration


def _check_takes_config(cls: type[Any], config: type[Any] | None) -> None:
    """Fails at registration, instead of at the first `create`, when `cls`
    can't be created with `config`."""
    signature = inspect.signature(cls)
    try:
        # Only the number of arguments matters here.
        bound = signature.bind() if config is None else signature.bind(config)
    except TypeError as e:
        takes = "no config" if config is None else "a config"
        raise RegistryError(
            f"'{cls.__name__}' can't be created with {takes}: {e}"
        ) from e
    if config is None:
        return
    [parameter] = bound.arguments
    expected = _config_class(cls) or typing.get_type_hints(cls.__init__).get(
        parameter
    )
    if isinstance(expected, type) and not issubclass(config, expected):
        raise RegistryError(
            f"'{cls.__name__}' takes a '{expected.__name__}', "
            f"not a '{config.__name__}'."
        )


def _config_class(cls: type[Any]) -> type[Any] | None:
    """The `C` of the `Configured[C]` base of `cls`, if it has one."""
    args = type_arguments(cls, Configured)
    if args is None:
        return None
    if not args or not isinstance(args[0], type):
        raise RegistryError(
            f"'{cls.__name__}' doesn't name its config class: {args}"
        )
    return args[0]


def load_modules(package: ModuleType, recursive: bool = False) -> None:
    """Imports the modules of `package`, which registers their plugins, and
    with `recursive` those of its subpackages. Skips modules whose extra isn't
    installed."""
    package_path = package.__path__
    package_name = package.__name__

    for _, module_name, is_pkg in pkgutil.iter_modules(
        package_path, package_name + "."
    ):
        log.debug("Loading module", extra={"module_name": module_name})
        try:
            pkg = importlib.import_module(module_name)
        except MissingExtraError as e:
            # Its plugins stay unregistered.
            log.info(
                "Skipped module without its extra",
                extra={"module_name": module_name, "extra": e.extra},
            )
            continue
        if recursive and is_pkg:
            load_modules(pkg, recursive=True)
