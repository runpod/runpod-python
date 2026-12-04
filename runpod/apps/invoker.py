"""sync-by-default invocation with an async escape hatch.

an Invoker wraps a coroutine factory. calling it blocks and returns the
result; calling `.aio(...)` returns the coroutine for the caller to await.

    handle.remote(x)            # sync, blocks
    await handle.remote.aio(x)  # async

a StreamInvoker is the same idea for async generators: calling it
returns a sync iterator, `.aio(...)` returns the async iterator.
"""

from collections.abc import AsyncIterator, Callable, Coroutine, Iterator
from typing import Any

from .context import block

CoroFactory = Callable[..., Coroutine[Any, Any, Any]]
AsyncGenFactory = Callable[..., AsyncIterator[Any]]


class Invoker:
    __slots__ = ("_factory", "_sync_factory")

    def __init__(
        self, factory: CoroFactory, *, sync_factory: Callable | None = None
    ):
        self._factory = factory
        self._sync_factory = sync_factory

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        if self._sync_factory is not None:
            return self._sync_factory(*args, **kwargs)
        return block(self._factory(*args, **kwargs))

    def aio(self, *args: Any, **kwargs: Any) -> Coroutine[Any, Any, Any]:
        return self._factory(*args, **kwargs)


async def close_iterator(iterator: Any) -> None:
    """close an inner iterator owned by a forwarding generator.

    `async for` does not close its iterator when the enclosing generator is
    closed, so a forwarding generator must close its source itself; otherwise
    a source the caller still references stays suspended and its cleanup
    never runs. closing an exhausted generator is a no-op.
    """
    aclose = getattr(iterator, "aclose", None)
    if aclose is not None:
        await aclose()
        return
    close = getattr(iterator, "close", None)
    if close is not None:
        close()


class StreamInvoker:
    __slots__ = ("_factory",)

    def __init__(self, factory: AsyncGenFactory):
        self._factory = factory

    def __call__(self, *args: Any, **kwargs: Any) -> Iterator[Any]:
        agen = self._factory(*args, **kwargs)

        async def advance() -> Any:
            return await agen.__anext__()

        # true only while agen is suspended at a yield, the one state in which
        # it is safe and necessary to close it.
        parked_at_yield = False
        try:
            while True:
                try:
                    item = block(advance())
                except StopAsyncIteration:
                    return
                parked_at_yield = True
                yield item
                parked_at_yield = False
        finally:
            # a consumer that stops early (break, exception, close()) would
            # otherwise leave the async generator suspended on the background
            # loop, so its finally blocks and open connections never release.
            # skip when an advance raised: the bridge already cancelled it and
            # its cleanup may still be running, so a concurrent aclose() would
            # fail and replace the original exception. skip after exhaustion
            # too: there is nothing left to close.
            aclose = getattr(agen, "aclose", None)
            if aclose is not None and parked_at_yield:
                block(aclose())

    def aio(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        return self._factory(*args, **kwargs)
