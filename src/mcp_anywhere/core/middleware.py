"""FastMCP middleware to filter tools based on database enable/disable state.

This integrates with FastMCP's middleware lifecycle (e.g., on_list_tools)
so filtering happens at the correct protocol layer, before tools are exposed.

References:
- Filtering is performed by overriding the FastMCP middleware hook that lists tools,
  similar to patterns used in related projects [server.py][1], [middleware.py][2].

"""

import asyncio
from typing import Any

from fastmcp.server.middleware import Middleware, MiddlewareContext
from sqlalchemy import select

from mcp_anywhere.auth.models import UserToolPermission
from mcp_anywhere.core.tool_cache import mark_listing_degraded, tool_list_cache
from mcp_anywhere.database import MCPServerTool, get_async_session
from mcp_anywhere.logging_config import get_logger

logger = get_logger(__name__)


class MountedListTimeoutMiddleware(Middleware):
    """Bounds how long a mounted server may take to answer a listing.

    The router lists every mounted server in turn and skips one that raises, so a
    server that misses the deadline drops out of that listing instead of hanging it
    for every client.
    """

    def __init__(self, timeout: float) -> None:
        """Give each listing ``timeout`` seconds; 0 or less means no deadline."""
        self._timeout = timeout if timeout > 0 else None

    async def _bounded(self, context: MiddlewareContext, call_next):
        try:
            return await asyncio.wait_for(call_next(context), self._timeout)
        except TimeoutError as exc:
            mark_listing_degraded()
            raise TimeoutError(
                f"{context.method} did not answer within {self._timeout:g}s"
            ) from exc

    async def on_list_tools(self, context: MiddlewareContext, call_next):
        return await self._bounded(context, call_next)

    async def on_list_resources(self, context: MiddlewareContext, call_next):
        return await self._bounded(context, call_next)

    async def on_list_resource_templates(self, context: MiddlewareContext, call_next):
        return await self._bounded(context, call_next)

    async def on_list_prompts(self, context: MiddlewareContext, call_next):
        return await self._bounded(context, call_next)


class ToolFilterMiddleware(Middleware):
    """FastMCP middleware that filters disabled tools during tools/list.

    Hooks into FastMCP's lifecycle so tools are filtered before exposure.
    """

    async def on_list_tools(self, context: MiddlewareContext, call_next):
        """Called by FastMCP before returning the available tools list.

        Args:
            context: Middleware context from FastMCP
            call_next: Function to continue middleware chain

        Returns:
            list[Any]: Filtered list with disabled tools removed
        """

        # Get the tools from the next middleware in the chain. That call fans out to
        # every mounted server, so it is the expensive half of a listing; the cache
        # holds its result when TOOL_LIST_CACHE_TTL is set. Only the *unfiltered*
        # catalogue is cached -- the per-user filtering below still runs every time,
        # so a cache can never widen what a caller sees.
        tools = await tool_list_cache.get_or_populate(lambda: call_next(context))

        user_data = []

        if context.fastmcp_context.get_http_request().state.user:
            user_data = context.fastmcp_context.get_http_request().state.user
        else:
            logger.error(f"No user data attached to request, unable to filter user tooling")
            return tools

        try:
            disabled_tools = await self._get_disabled_tools_async()
            denied_tools = await self._get_denied_tools_async(user_data["id"])

            combined_tools = disabled_tools.union(denied_tools)
        except Exception as exc:  # Do not fail tool listing on DB errors
            logger.exception(f"Tool filtering skipped due to DB error: {exc}")
            return tools

        if not disabled_tools:
            return tools

        filtered = self._filter_tools(list(tools), combined_tools)
        logger.info(
            f"ToolFilterMiddleware: filtered tools to {len(filtered)} allowed / enabled items"
        )
        return filtered

    @staticmethod
    async def _get_disabled_tools_async() -> set[str]:
        """Query disabled tool names from the database.

        Returns:
            set[str]: Set of disabled tool names
        """
        disabled: set[str] = set()
        async with get_async_session() as db_session:
            stmt = select(MCPServerTool.tool_name).where(
                MCPServerTool.is_enabled == False
            )
            result = await db_session.execute(stmt)
            for name in result.scalars().all():
                disabled.add(name)
        logger.debug(f"Disabled tools from DB: {len(disabled)}")
        return disabled

    @staticmethod
    async def _get_denied_tools_async(user_id: str) -> set[str]:
        """Query denied user tool names from the database.

        Returns:
            set[str]: Set of denied tool names
        """
        logger.debug(f"Fetching tools from DB for user {user_id}")
        denied_tools: set[str] = set()
        async with get_async_session() as db_session:
            stmt = (
                select(MCPServerTool.tool_name)
                .join(UserToolPermission)
                .where(
                    UserToolPermission.user_id == user_id,
                    UserToolPermission.permission == "deny",
                )
            )
            result = await db_session.execute(stmt)
            for name in result.scalars().all():
                denied_tools.add(name)

        logger.debug(f"Denied tools from DB for user {user_id}: {len(denied_tools)}")
        return denied_tools

    def _filter_tools(self, tools: list[Any], denied_tools: set[str]) -> list[Any]:
        """Filter a list of tools based on denied / disabled names.

        Args:
            tools: List of tool objects or dictionaries
            denied_tools: Set of denied / disabled tool names

        Returns:
            list[Any]: Filtered list containing only enabled tools
        """
        enabled: list[Any] = []
        for tool in tools:
            if not self._is_tool_denied(tool, denied_tools):
                enabled.append(tool)
            else:
                logger.debug(f"Filtering disabled tool: {self._get_tool_name(tool)}")
        return enabled

    def _is_tool_denied(self, tool: Any, denied_tools: set[str]) -> bool:
        name = self._get_tool_name(tool)
        return bool(name and name in denied_tools)

    @staticmethod
    def _get_tool_name(tool: Any) -> str:
        if hasattr(tool, "name"):
            return tool.name
        if isinstance(tool, dict) and "name" in tool:
            return tool["name"]
        return ""
