"""Tests for the MCP client (server.mcp.client).

Covers the Streamable HTTP transport fix: the client must be able to connect
to MCP servers that implement the current streamable-HTTP transport (the
legacy SSE transport cannot talk to them), list their tools, and call them.
"""

import asyncio
import socket
import threading
import time
from unittest.mock import patch

import pytest
from mcp.types import CallToolResult, TextContent, Tool

from server.mcp.client import McpServerClient


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _FakeSession:
    """Minimal stand-in for mcp.ClientSession used by the unit tests."""

    def __init__(self, read_stream, write_stream):
        self.read_stream = read_stream
        self.write_stream = write_stream

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def initialize(self):
        class _Info:
            name = "fake-server"
            version = "9.9.9"

        class _Result:
            serverInfo = _Info()

        return _Result()

    async def list_tools(self):
        class _Result:
            tools = [
                Tool(
                    name="add",
                    description="Add two numbers",
                    inputSchema={
                        "type": "object",
                        "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
                        "required": ["a", "b"],
                    },
                )
            ]

        return _Result()

    async def call_tool(self, name, arguments):
        return CallToolResult(
            content=[TextContent(type="text", text=str(arguments.get("a", 0) + arguments.get("b", 0)))]
        )


def _fake_transport(read="r", write="w"):
    """Async context manager mimicking streamablehttp_client (yields a 3-tuple)."""

    class _CM:
        async def __aenter__(self):
            return (read, write, lambda: "session-1")

        async def __aexit__(self, *exc):
            return False

    return _CM()


SERVER_CONFIG = {
    "id": 42,
    "name": "Test Calc",
    "url": "http://127.0.0.1:1/mcp",  # never actually dialed in the unit test
}


def test_connect_uses_streamable_http_transport():
    """connect() must use the streamable-HTTP transport, not the legacy SSE one."""
    client = McpServerClient(dict(SERVER_CONFIG))
    with patch("server.mcp.client.streamable_http_client", return_value=_fake_transport()) as m_transport, \
         patch("server.mcp.client.ClientSession", _FakeSession):
        connected = asyncio.run(client.connect())

    assert connected is True
    m_transport.assert_called_once_with(SERVER_CONFIG["url"])
    assert client.get_server_info() == {"name": "fake-server", "version": "9.9.9"}


def test_list_tools_converts_to_openai_function_format():
    client = McpServerClient(dict(SERVER_CONFIG))
    with patch("server.mcp.client.streamable_http_client", return_value=_fake_transport()), \
         patch("server.mcp.client.ClientSession", _FakeSession):
        tools = asyncio.run(client.list_tools())

    assert len(tools) == 1
    fn = tools[0]["function"]
    assert fn["name"] == "mcp_test_calc_add"
    assert fn["description"] == "Add two numbers"
    assert tools[0]["_mcp_server_id"] == 42
    assert tools[0]["_mcp_tool_name"] == "add"


def test_call_tool_returns_result():
    client = McpServerClient(dict(SERVER_CONFIG))
    with patch("server.mcp.client.streamable_http_client", return_value=_fake_transport()), \
         patch("server.mcp.client.ClientSession", _FakeSession):
        result = asyncio.run(client.call_tool("add", {"a": 2, "b": 3}))

    assert result.content[0].text == "5"


def test_connect_to_real_streamable_http_server():
    """End-to-end: connect to a real MCP server speaking streamable HTTP,
    list its tools and call one. This is the scenario that broke when the
    client only implemented the legacy SSE transport."""
    import uvicorn
    from mcp.server.fastmcp import FastMCP

    port = _free_port()
    mcp_app = FastMCP("test-calc")

    @mcp_app.tool()
    def add(a: float, b: float) -> float:
        """Add two numbers."""
        return a + b

    asgi_app = mcp_app.streamable_http_app()
    config = uvicorn.Config(asgi_app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.1)
    assert server.started, "test MCP server did not start"

    client = McpServerClient({
        "id": 1,
        "name": "test-calc",
        "url": f"http://127.0.0.1:{port}/mcp",
    })

    async def scenario():
        assert await client.connect()
        tools = await client.list_tools()
        names = [t["function"]["name"] for t in tools]
        assert "mcp_test_calc_add" in names
        result = await client.call_tool("add", {"a": 2, "b": 3})
        await client.disconnect()
        return names, result

    try:
        names, result = asyncio.run(scenario())
        text = result.content[0].text
        assert "5" in text or float(text.replace(",", "")) == 5.0
    finally:
        server.should_exit = True
        thread.join(timeout=5)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])