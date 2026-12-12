"""Caller tips served in the tool descriptions.

Claude Code loads MCP skills only in interactive sessions, so the tips a
caller needs ride in the tool descriptions too, which every client gets.
"""

from __future__ import annotations

import json

import pytest
from fastmcp import Client

from crawler import mcp_server

LONG_DASHES = ("—", "–")


async def _served() -> dict[str, str]:
    """Each tool's served text: description plus input schema."""
    async with Client(mcp_server.mcp) as client:
        tools = await client.list_tools()
    return {
        tool.name: (tool.description or "") + json.dumps(tool.inputSchema)
        for tool in tools
    }


@pytest.mark.parametrize(
    "tool, tip",
    [
        ("crawl", "action=raw"),
        ("crawl", "pmc-oa-opendata"),
        ("crawl", "eutils.ncbi.nlm.nih.gov"),
        ("crawl", "/thing:<id>"),
        ("crawl", "with wait_for or wait_ms"),
        ("crawl", "can reach Firecrawl again"),
        ("crawl", "local document tier before paid Firecrawl"),
        ("crawl", "not once per URL in a loop"),
        ("crawl", "new-shopper prices"),
        ("crawl", "site-login"),
        ("crawl", "25k-token limit"),
        ("crawl", "status pages"),
        ("crawl_site", "lower max_pages and max_depth"),
        ("search", "lower max_results"),
        ("reddit_posts", "36 h"),
        ("reddit_thread", "36 h"),
    ],
)
async def test_tip_is_served(tool, tip):
    assert tip in (await _served())[tool]


async def test_no_long_dashes():
    for name, text in (await _served()).items():
        assert not any(dash in text for dash in LONG_DASHES), name
