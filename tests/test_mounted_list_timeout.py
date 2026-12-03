"""A mounted server that stops answering must not take tools/list down with it.

tools/list fans out to every mounted server in turn. On 2026-12-03 one backend hung
inside a tool call and never answered again, so every listing waited on it forever and
no client could load any tool. Each mounted server gets a deadline for its listings;
one that misses it is left out of that listing instead of blocking the rest.
"""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastmcp import Client, FastMCP
from fastmcp.server.middleware import Middleware

from mcp_anywhere.config import Config
from mcp_anywhere.core import mcp_manager as manager_module
from mcp_anywhere.core.mcp_manager import MCPManager
from mcp_anywhere.core.tool_cache import ToolListCache

DEADLINE = 0.5


class HangOnList(Middleware):
    """Stands in for a backend whose stdio process stopped answering."""

    async def on_list_tools(self, context, call_next):
        await asyncio.Event().wait()

    async def on_list_prompts(self, context, call_next):
        await asyncio.Event().wait()


def backend(name: str, *, hangs: bool = False) -> FastMCP:
    server = FastMCP(name)

    @server.tool(name="ping")
    def _ping() -> str:
        return "ok"

    @server.prompt(name="greet")
    def _greet() -> str:
        return "hello"

    if hangs:
        server.add_middleware(HangOnList())
    return server


@pytest.fixture
def mount(monkeypatch):
    """Mount in-memory backends through MCPManager.add_server, the production path.

    Only the docker side is replaced: the proxy is still built by FastMCP.as_proxy and
    the deadline is whatever add_server attaches to it.
    """
    monkeypatch.setattr(Config, "MOUNTED_LIST_TIMEOUT", DEADLINE)
    monkeypatch.setattr(
        manager_module,
        "create_mcp_config",
        lambda server: {"new": {"command": "unused"}, "existing": {"command": "unused"}},
    )
    monkeypatch.setattr(
        manager_module,
        "ContainerManager",
        lambda: Mock(_is_container_healthy=Mock(return_value=True)),
    )

    # Discovery at mount time records tools in the database; not under test here.
    monkeypatch.setattr(MCPManager, "_discover_server_tools", AsyncMock(return_value=[]))

    router = FastMCP("router")
    manager = MCPManager(router)
    real_as_proxy = FastMCP.as_proxy

    async def add(server_id: str, server: FastMCP) -> None:
        monkeypatch.setattr(
            manager_module.FastMCP, "as_proxy", lambda config: real_as_proxy(server)
        )
        await manager.add_server(SimpleNamespace(id=server_id, name=server.name))

    return router, add


async def test_tools_list_skips_a_mounted_server_that_never_answers(mount):
    router, add = mount
    await add("aaaa1111", backend("healthy"))
    await add("bbbb2222", backend("stuck", hangs=True))
    await add("cccc3333", backend("also-healthy"))

    started = time.monotonic()
    async with Client(router) as client:
        tools = await asyncio.wait_for(client.list_tools(), timeout=5)
    elapsed = time.monotonic() - started

    assert {t.name for t in tools} == {"aaaa1111_ping", "cccc3333_ping"}
    assert elapsed < 3


async def test_prompts_list_skips_a_mounted_server_that_never_answers(mount):
    router, add = mount
    await add("aaaa1111", backend("healthy"))
    await add("bbbb2222", backend("stuck", hangs=True))

    async with Client(router) as client:
        prompts = await asyncio.wait_for(client.list_prompts(), timeout=5)

    assert [p.name for p in prompts] == ["aaaa1111_greet"]


async def test_a_listing_missing_a_server_is_not_cached(mount):
    cache = ToolListCache(ttl=60)
    router, add = mount
    await add("aaaa1111", backend("healthy"))
    await add("bbbb2222", backend("stuck", hangs=True))

    partial = await cache.get_or_populate(router._list_tools)

    assert {t.key for t in partial} == {"aaaa1111_ping"}
    assert cache._fresh() is None


async def test_a_complete_listing_is_still_cached(mount):
    cache = ToolListCache(ttl=60)
    router, add = mount
    await add("aaaa1111", backend("healthy"))

    await cache.get_or_populate(router._list_tools)

    assert {t.key for t in cache._fresh()} == {"aaaa1111_ping"}
