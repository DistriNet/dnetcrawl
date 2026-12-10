from dnetcrawl import Command, Entry


def test_child_has_its_own_config() -> None:
    seed = Command(Entry("a.com"), config={"engine_config": {"x": 1}})

    child = seed.derive_child(Entry("b.com"), "g")

    assert child.config == seed.config
    assert child.config is not seed.config
