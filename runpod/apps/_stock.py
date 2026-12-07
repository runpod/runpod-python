"""stock lookup contract shared by placement and volume resolution."""

from collections.abc import Iterable
from typing import Protocol

StockKey = tuple[str, str, int]


class StockSource(Protocol):
    async def fetch(
        self, keys: Iterable[StockKey], *, datacenters: Iterable[str] | None = None
    ) -> None:
        raise NotImplementedError

    def score(self, key: StockKey, dc: str) -> int:
        raise NotImplementedError
