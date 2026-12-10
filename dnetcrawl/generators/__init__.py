"""Generators derive new commands: seed generators before a visit, generators
from its result.
"""

from dnetcrawl.generators.base import (
    Generator,
    SeedGenerator,
    generator_registry,
    seed_generator_registry,
)

__all__ = [
    "Generator",
    "SeedGenerator",
    "generator_registry",
    "seed_generator_registry",
]
