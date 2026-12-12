"""Shared pytest fixtures."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _disable_browser_auto_install(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests offline: never download Chromium during a test run."""
    monkeypatch.setenv("PLAYWRIGHT_AUTO_INSTALL", "false")


@pytest.fixture(autouse=True)
def _clear_search_provider_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests offline: a local .env must not activate search providers."""
    for name in (
        "YDC_API_KEY", "SEARXNG_URL", "SEARXNG_USERNAME", "SEARXNG_PASSWORD",
        "SEARXNG_EXTRA_HEADERS",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _browser_tier_only(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Keep tests offline and deterministic: the fetch chain uses only the
    (mocked) Crawl4AI browser tier, no cache, no Firecrawl.

    Router tests override these per test."""
    from crawler import fetch_chain, firecrawl_tier

    monkeypatch.setenv("FETCH_TIERS", "browser")
    monkeypatch.setenv("FETCH_CACHE_TTL", "0")
    monkeypatch.setenv("FETCH_CACHE_PATH", str(tmp_path / "fetch.sqlite"))
    monkeypatch.setenv("FETCH_MIN_CHARS", "0")
    monkeypatch.delenv("FIRECRAWL_API_KEY", raising=False)
    # Never a real Firecrawl Local service on this machine; tests that use
    # the tier point it at a fake one.
    from crawler import firecrawl_local

    monkeypatch.setenv("FIRECRAWL_LOCAL_URL", "off")
    monkeypatch.delenv("FIRECRAWL_LOCAL_BIN", raising=False)
    monkeypatch.setenv("FIRECRAWL_LOCAL_LOG_PATH", str(tmp_path / "firecrawl-local.jsonl"))
    firecrawl_local.reset()
    monkeypatch.setattr(fetch_chain, "_cache", None)
    # No real waits between AliExpress pages; the fetch log goes to tmp.
    monkeypatch.setenv("ALIEXPRESS_GAP_MIN_S", "0")
    monkeypatch.setenv("ALIEXPRESS_GAP_MAX_S", "0")
    monkeypatch.setenv(
        "ALIEXPRESS_LOG_PATH", str(tmp_path / "aliexpress-fetches.jsonl")
    )
    firecrawl_tier.reset_approval()


FIRECRAWL_LOCAL_FIXTURES = __import__("pathlib").Path(__file__).parent / "fixtures" / "firecrawl_local"


class FakeFirecrawlLocal:
    """A stand-in for ``firecrawl-local serve`` behind httpx.MockTransport.

    ``cloud`` is the FIRECRAWL_CLOUD mode it pretends to run with; the real
    service answers the router's OPTIONS check with 501 CLOUD_ONLY only when
    that is off. ``running = False`` refuses every connection.
    """

    def __init__(self) -> None:
        self.cloud = "off"
        self.running = True
        self.pages: dict = {}
        self.requests: list = []

    def page(self, url: str, *, fixture: str = "", body: dict | None = None, status: int = 200):
        import json

        if fixture:
            body = json.loads((FIRECRAWL_LOCAL_FIXTURES / f"{fixture}.json").read_text())
            meta = body["data"]["metadata"]
            meta["sourceURL"] = meta["url"] = url
        self.pages[url] = (status, body)

    def html(self, url: str, markdown: str, raw_html: str = "", **meta):
        data = {
            "markdown": markdown,
            "rawHtml": raw_html,
            "metadata": {"url": url, "statusCode": 200, "engine": "local-fetch", **meta},
        }
        self.pages[url] = (200, {"success": True, "data": data})

    def handler(self, request):
        import json

        import httpx

        self.requests.append(request)
        if not self.running:
            raise httpx.ConnectError("connection refused", request=request)
        path = request.url.path
        if path == "/health":
            return httpx.Response(
                200, json={"status": "ok", "engine": "firecrawl-local", "version": "0.1.1"}
            )
        if request.method == "OPTIONS" and path.startswith("/v2/"):
            if self.cloud == "off":
                return httpx.Response(501, json={"success": False, "code": "CLOUD_ONLY"})
            return httpx.Response(403, json={"success": False, "code": "CROSS_SITE_REQUEST"})
        if path == "/v2/scrape" and request.method == "POST":
            url = json.loads(request.content)["url"]
            if url in self.pages:
                status, body = self.pages[url]
                return httpx.Response(status, json=body)
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {"markdown": "", "metadata": {"statusCode": 404, "engine": "local-fetch"}},
                },
            )
        return httpx.Response(404, json={"success": False, "code": "NOT_FOUND"})

    def scrapes(self) -> list:
        return [r for r in self.requests if r.url.path == "/v2/scrape"]


@pytest.fixture
def fake_local(monkeypatch: pytest.MonkeyPatch) -> FakeFirecrawlLocal:
    """Firecrawl Local on http://127.0.0.1:3002, faked; the tier is enabled."""
    import httpx

    from crawler import firecrawl_local

    fake = FakeFirecrawlLocal()
    transport = httpx.MockTransport(fake.handler)
    monkeypatch.setenv("FIRECRAWL_LOCAL_URL", "http://127.0.0.1:3002")
    monkeypatch.setattr(
        firecrawl_local,
        "_client",
        lambda timeout: httpx.AsyncClient(transport=transport, timeout=timeout),
    )
    monkeypatch.setattr(
        firecrawl_local,
        "_sync_client",
        lambda timeout: httpx.Client(transport=transport, timeout=timeout),
    )
    firecrawl_local.reset()
    return fake
