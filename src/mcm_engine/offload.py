"""Run sync tools off the event loop, one at a time (#89). The loop stays free
for /healthz and protocol traffic; the limit of one keeps the order tools
have always run in."""
from __future__ import annotations

import functools
import inspect

import anyio
import anyio.to_thread


def offloading(mcp) -> None:
    """Make every sync tool registered on ``mcp`` from now on run in a worker
    thread, serialized. The plain function stays at ``tool.fn.__wrapped__``,
    and is what the decorator hands back, so a tool can call a sibling (#425)."""
    register = mcp.tool
    state: dict = {}

    def limiter() -> anyio.CapacityLimiter:
        if "one" not in state:  # needs a running loop, so not at import
            state["one"] = anyio.CapacityLimiter(1)
        return state["one"]

    def tool(*args, **kwargs):
        decorate = register(*args, **kwargs)

        def wrap(fn):
            if inspect.iscoroutinefunction(fn):
                decorate(fn)
                return fn

            @functools.wraps(fn)
            async def offloaded(*a, **k):
                return await anyio.to_thread.run_sync(
                    functools.partial(fn, *a, **k), limiter=limiter())

            decorate(offloaded)
            return fn

        return wrap

    mcp.tool = tool
