"""sync-by-default invocation with an async escape hatch.

an Invoker wraps a coroutine factory. calling it blocks and returns the
result; calling `.aio(...)` returns the coroutine for the caller to await.

    handle.remote(x)            # sync, blocks
    await handle.remote.aio(x)  # async

a StreamInvoker is the same idea for async generators: calling it
returns a sync iterator, `.aio(...)` returns the async iterator.
"""

from typing import Any, AsyncIterator, Callable, Coroutine, Iterator, Optional

from .context import block

CoroFactory = Callable[..., Coroutine[Any, Any, Any]]
AsyncGenFactory = Callable[..., AsyncIterator[Any]]


class Invoker:
    __slots__ = ("_factory", "_sync_factory")

    def __init__(
        self, factory: CoroFactory, *, sync_factory: Optional[Callable] = None
    ):
        self._factory = factory
        self._sync_factory = sync_factory

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        if self._sync_factory is not None:
            return self._sync_factory(*args, **kwargs)
        return block(self._factory(*args, **kwargs))

    def aio(self, *args: Any, **kwargs: Any) -> Coroutine[Any, Any, Any]:
        return self._factory(*args, **kwargs)


class StreamInvoker:
    __slots__ = ("_factory",)

    def __init__(self, factory: AsyncGenFactory):
        self._factory = factory

    def __call__(self, *args: Any, **kwargs: Any) -> Iterator[Any]:
        agen = self._factory(*args, **kwargs)
        advancing = False
        try:
            while True:
                advancing = True
                try:
                    item = block(agen.__anext__())
                except StopAsyncIteration:
                    return
                advancing = False
                yield item
        finally:
            # a consumer that stops early (break, exception, close()) would
            # otherwise leave the async generator suspended on the background
            # loop, so its finally blocks and open connections never release.
            # skip when an advance raised: the bridge already cancelled it and
            # its cleanup may still be running, so a concurrent aclose() would
            # fail and replace the original exception.
            aclose = getattr(agen, "aclose", None)
            if aclose is not None and not advancing:
                block(aclose())

    def aio(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        return self._factory(*args, **kwargs)
