import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

@pytest.fixture
def scripted() -> Any:
    """Run a client against a server function. Both work in one event loop."""
    def run(server: Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]], client: Callable[[int], Awaitable[Any]]) -> Any:
        async def main() -> Any:
            async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
                try:
                    await server(reader, writer)
                except (OSError, EOFError):
                    pass
                finally:
                    writer.close()
            listening = await asyncio.start_server(handle, "127.0.0.1", 0)
            async with listening:
                return await asyncio.wait_for(client(listening.sockets[0].getsockname()[1]), 20)
        return asyncio.run(main())
    return run
