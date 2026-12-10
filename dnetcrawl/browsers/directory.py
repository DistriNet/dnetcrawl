import asyncio
import shutil
import tempfile

from dnetcrawl.resource import Resource


class TemporaryDirectory(Resource):
    """A new directory, removed with everything in it on stop."""

    __path: str | None = None

    def __init__(self, prefix: str) -> None:
        self.__prefix = prefix

    @property
    def path(self) -> str:
        if self.__path is None:
            raise RuntimeError("Directory not created yet")
        return self.__path

    async def _start(self) -> None:
        self.__path = tempfile.mkdtemp(prefix=self.__prefix)

    async def _stop(self) -> None:
        if self.__path is not None:
            await asyncio.to_thread(shutil.rmtree, self.__path)
