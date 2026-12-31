"""A server of the official SDK that reports two changes after each subscription."""

import asyncio
from collections.abc import Callable
from typing import Any

from mcp.server import MCPServer
from mcp.server.subscriptions import InMemorySubscriptionBus
from mcp.shared.subscriptions import ResourceUpdated, ToolsListChanged


class Bus(InMemorySubscriptionBus):
    def subscribe(self, listener: Callable[[Any], None]) -> Callable[[], None]:
        for event in (ToolsListChanged(), ResourceUpdated(uri="file:///notes"), ResourceUpdated(uri="file:///other.txt")):
            asyncio.get_running_loop().call_later(0.2, listener, event)
        return super().subscribe(listener)


MCPServer("events", subscriptions=Bus()).run("stdio")
