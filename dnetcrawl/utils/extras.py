class MissingExtraError(ImportError):
    """A module needs the dependencies of an extra, `dnetcrawl[<extra>]`,
    which aren't installed."""

    def __init__(self, module: str, extra: str) -> None:
        super().__init__(
            f"{module} needs the '{extra}' extra: "
            f"pip install 'dnetcrawl[{extra}]'",
            name=module,
        )
        self.extra = extra
