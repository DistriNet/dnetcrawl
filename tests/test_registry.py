"""`Registry`: registering classes by name and creating them from raw config."""

import dataclasses
from abc import ABC, abstractmethod

import pytest

from dnetcrawl import Configured, Registry, RegistryError


class Animal:
    pass


@dataclasses.dataclass
class DogConfig:
    name: str
    age: int = 0


@dataclasses.dataclass
class PuppyConfig(DogConfig):
    toy: str = "ball"


def make_registry() -> Registry[Animal]:
    animals = Registry(Animal, "animal")

    @animals.register("dog", DogConfig)
    class Dog(Animal):
        def __init__(self, config: DogConfig) -> None:
            self.config = config

    @animals.register("fish")
    class Fish(Animal):
        pass

    return animals


def test_creates_with_parsed_config() -> None:
    dog = make_registry().create("dog", {"name": "Rex"})

    assert vars(dog) == {"config": DogConfig(name="Rex", age=0)}


def test_accepts_parsed_config() -> None:
    config = DogConfig(name="Rex")
    dog = make_registry().create("dog", config)

    assert vars(dog)["config"] is config


@pytest.mark.parametrize("config", [None, {}])
def test_creates_without_config(config: dict[str, object] | None) -> None:
    assert type(make_registry().create("fish", config)).__name__ == "Fish"


def test_unknown_name_lists_registered_names() -> None:
    with pytest.raises(RegistryError, match=r"'cat' \(registered: dog, fish\)"):
        make_registry().create("cat")


@pytest.mark.parametrize(
    ("config", "error"),
    [
        ({}, "required field missing @ \\$.name"),
        (None, "required field missing @ \\$.name"),
        ({"name": "Rex", "color": "brown"}, "extra fields found"),
        ({"name": "Rex", "age": "3"}, "expected int @ \\$.age"),
    ],
)
def test_invalid_config_raises(config: object, error: str) -> None:
    with pytest.raises(RegistryError, match=error):
        make_registry().create("dog", config)


def test_unexpected_config_raises() -> None:
    with pytest.raises(RegistryError, match="takes no config"):
        make_registry().create("fish", {"fins": 2})


def test_registering_twice_raises() -> None:
    animals = make_registry()

    with pytest.raises(RegistryError, match="registered twice"):
        animals.register("fish")(Animal)


def register_dog(config: type[object] | None) -> None:
    """Registers a class that takes a `DogConfig`, with `config`."""
    animals = Registry(Animal, "animal")

    class Dog(Animal):
        def __init__(self, config: DogConfig) -> None:
            pass

    animals.register("dog", config)(Dog)


def test_registering_subclass_config_is_allowed() -> None:
    register_dog(PuppyConfig)


@pytest.mark.parametrize(
    ("config", "error"),
    [
        (None, "can't be created with no config"),
        (str, "takes a 'DogConfig', not a 'str'"),
    ],
)
def test_registering_mismatching_config_raises(
    config: type[object] | None, error: str
) -> None:
    with pytest.raises(RegistryError, match=error):
        register_dog(config)


def test_registering_config_for_class_without_one_raises() -> None:
    animals = Registry(Animal, "animal")

    with pytest.raises(RegistryError, match="can't be created with a config"):
        animals.register("fish", DogConfig)(Animal)


def test_registering_class_of_another_kind_raises() -> None:
    animals = Registry(Animal, "animal")

    with pytest.raises(RegistryError, match="'DogConfig' is not a 'Animal'"):
        animals.register("dog", DogConfig)(DogConfig)


def test_registering_abstract_class_raises() -> None:
    class Bird(Animal, ABC):
        @abstractmethod
        def fly(self) -> None: ...

    animals = Registry(Animal, "animal")

    with pytest.raises(RegistryError, match="'Bird' is abstract"):
        animals.register("bird")(Bird)


def test_registered_class_keeps_its_type() -> None:
    animals = Registry(Animal, "animal")

    @animals.register("cat")
    class Cat(Animal):
        def meow(self) -> str:
            return "meow"

    # Type checkers see `Cat`, not just an `Animal` class.
    assert Cat().meow() == "meow"


class ConfiguredDog(Animal, Configured[DogConfig]):
    pass


class Pet[C](Animal, Configured[C]):
    """Passes its config class on, like a plugin base class."""


class Puppy(Pet[PuppyConfig]):
    pass


@pytest.mark.parametrize(
    ("cls", "config"),
    [
        (ConfiguredDog, DogConfig(name="Rex")),
        (type("Subclass", (ConfiguredDog,), {}), DogConfig(name="Rex")),
        (Puppy, PuppyConfig(name="Rex")),
    ],
)
def test_configured_class_takes_config_of_its_base(
    cls: type[Animal], config: DogConfig
) -> None:
    animals = Registry(Animal, "animal")
    animals.register("dog")(cls)

    assert vars(animals.create("dog", {"name": "Rex"})) == {"config": config}


def test_configured_class_may_register_subclass_config() -> None:
    animals = Registry(Animal, "animal")
    animals.register("dog", PuppyConfig)(ConfiguredDog)

    assert vars(animals.create("dog", {"name": "Rex"})) == {
        "config": PuppyConfig(name="Rex")
    }


def test_configured_class_with_other_config_raises() -> None:
    animals = Registry(Animal, "animal")

    with pytest.raises(RegistryError, match="takes a 'PuppyConfig'"):
        animals.register("dog", DogConfig)(Puppy)


@pytest.mark.parametrize("cls", [Pet, type("Bare", (Animal, Configured), {})])
def test_configured_class_without_config_class_raises(
    cls: type[Animal],
) -> None:
    animals = Registry(Animal, "animal")

    with pytest.raises(RegistryError, match="doesn't name its config class"):
        animals.register("pet")(cls)
