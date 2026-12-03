"""mcp_server.py 가 MCP 규격대로 동작하는지 — 공식 MCP 파이썬 SDK 클라이언트로 확인 (SDK 없으면 건너뜀)."""
import asyncio
import json
import sys
from datetime import datetime, time

import pytest

from kstock_bot.agent import MCP_SERVER
from kstock_bot.api import ToolServer
from kstock_bot.demo import VirtualClock, make_demo_bot
from kstock_bot.tools import Tools

mcp = pytest.importorskip("mcp")


def test_official_mcp_client_lists_and_calls_tools(tmp_path):
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    day = datetime(2026, 12, 3).date()
    clock = VirtualClock(datetime.combine(day, time(10, 0)))
    with clock:
        bot = make_demo_bot(tmp_path / "h", clock, day)
        server = ToolServer(Tools(bot)).start()

        async def go():
            params = StdioServerParameters(command=sys.executable, args=[MCP_SERVER],
                                           env={"KSTOCK_API": server.url, "KSTOCK_TOKEN": server.token,
                                                "KSTOCK_AGENT": "sdk", "PYTHONIOENCODING": "utf-8"})
            async with stdio_client(params) as (r, w):
                async with ClientSession(r, w) as s:
                    await s.initialize()
                    tools = (await s.list_tools()).tools
                    q = await s.call_tool("quotes", {"symbols": ["900001", "DMOA"]})
                    bad = await s.call_tool("candles", {"symbol": "900001"})        # interval 빠짐
                    return tools, q, bad

        try:
            tools, q, bad = asyncio.run(go())
        finally:
            server.stop()
    assert len(tools) == 11 and all(getattr(t.annotations, "read_only_hint", None) or getattr(t.annotations, "readOnlyHint", None) for t in tools)
    rows = json.loads(q.content[0].text)
    assert not (getattr(q, "is_error", None) or getattr(q, "isError", None)) and [r["symbol"] for r in rows] == ["900001", "DMOA"] and rows[0]["name"] == "데모로봇"
    assert getattr(bad, "is_error", None) or getattr(bad, "isError", None)
    assert "잘못된 인자" in bad.content[0].text
    assert server.calls["sdk"] == ["quotes", "candles"]


def test_wrong_token_is_refused(tmp_path):
    import urllib.error
    import urllib.request

    class T:
        def specs(self):
            return []

        def call(self, n, a):
            return {}
    srv = ToolServer(T()).start()
    try:
        req = urllib.request.Request(srv.url + "/tools", headers={"X-Kstock-Token": "nope"})
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=5)
        assert e.value.code == 403
        assert srv.url.startswith("http://127.0.0.1:")
    finally:
        srv.stop()
