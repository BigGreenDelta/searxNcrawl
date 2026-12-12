"""Tiered fetch router: tier order, escalation, cache and the Firecrawl guard."""

from __future__ import annotations

import httpx
import pytest

from crawler import fetch_chain, firecrawl_tier
from crawler.document import CrawledDocument

LONG = "word " * 200  # comfortably above FETCH_MIN_CHARS


def _doc(url: str, markdown: str, tier: str, status: str = "success", error=None):
    return CrawledDocument(
        request_url=url,
        final_url=url,
        status=status,
        markdown=markdown,
        error_message=error,
        metadata={"fetched_via": tier},
    )


@pytest.fixture
def tiers(monkeypatch: pytest.MonkeyPatch):
    """Replace the three free tiers with scripted fakes; record the call order."""
    calls: list[str] = []
    script: dict[str, tuple[CrawledDocument, str] | Exception] = {}

    def make(name: str):
        async def run(url: str, timeout: int, **kwargs):
            calls.append(name)
            script.setdefault("_kwargs", {})[name] = {"timeout": timeout, **kwargs}
            outcome = script[name]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        return run

    monkeypatch.setattr(
        fetch_chain, "_RUNNERS", {n: make(n) for n in fetch_chain.FREE_TIERS}
    )
    monkeypatch.setenv("FETCH_TIERS", "http,browser,stealth,firecrawl")
    monkeypatch.setenv("FETCH_MIN_CHARS", "400")
    return calls, script


async def test_fast_tier_wins_when_page_is_full(tiers):
    calls, script = tiers
    script["http"] = (_doc("https://a.test", LONG, "http"), "")
    doc = await fetch_chain.fetch("https://a.test")
    assert doc.status == "success"
    assert doc.metadata["fetched_via"] == "http"
    assert calls == ["http"]


async def test_thin_page_escalates_to_browser_but_not_stealth_or_paid(tiers):
    calls, script = tiers
    script["http"] = (_doc("https://a.test", "short", "http"), "")
    script["browser"] = (_doc("https://a.test", "still short", "browser"), "")
    doc = await fetch_chain.fetch("https://a.test")
    assert calls == ["http", "browser"]
    assert doc.markdown == "still short"
    assert "short page" in doc.metadata["warning"]


SHELL_HTML = "<html><script>" + "x" * 200_000 + "</script><h1>Search</h1></html>"


async def test_script_shell_escalates_to_browser(tiers):
    calls, script = tiers
    script["http"] = (_doc("https://a.test", LONG, "http"), SHELL_HTML)
    script["browser"] = (_doc("https://a.test", LONG + " listings", "browser"), "")
    doc = await fetch_chain.fetch("https://a.test")
    assert calls == ["http", "browser"]
    assert doc.metadata["fetched_via"] == "browser"
    assert "script shell" in doc.metadata["tiers_tried"][0]


async def test_script_shell_falls_back_to_http_text_without_stealth_or_paid(tiers):
    calls, script = tiers
    script["http"] = (_doc("https://a.test", LONG, "http"), SHELL_HTML)
    script["browser"] = RuntimeError("browser crashed")
    script["stealth"] = RuntimeError("stealth crashed")
    doc = await fetch_chain.fetch("https://a.test")
    # a shell is not "a free tier returned the page": the paid tier is tried
    # (here it has no key), and the result is a failure carrying the text
    assert any(
        a.startswith("firecrawl:") and "skipped" not in a
        for a in doc.metadata["tiers_tried"]
    )
    assert doc.status == "failed" and doc.metadata["incomplete"] is True
    assert doc.markdown == LONG and doc.metadata["fetched_via"] == "http"


async def test_aliexpress_slider_captcha_counts_as_blocked(tiers):
    calls, script = tiers
    captcha = (
        "<html><head><title>CAPTCHA Verification</title></head><body>"
        + "<script>x</script>" * 20000
        + "</body></html>"
    )
    script["http"] = (_doc("https://a.test", LONG, "http"), SHELL_HTML)
    script["browser"] = (
        _doc("https://a.test", "Please drag the slider to verify", "browser"),
        captcha,
    )
    script["stealth"] = (_doc("https://a.test", LONG + " listings", "stealth"), "")
    doc = await fetch_chain.fetch("https://a.test")
    assert "browser: challenge page" in doc.metadata["tiers_tried"]
    assert doc.metadata["fetched_via"] == "stealth"


async def test_declined_spend_after_shell_returns_incomplete_with_reason(
    tiers, monkeypatch
):
    calls, script = tiers
    script["http"] = (_doc("https://a.test", LONG, "http"), SHELL_HTML)
    script["browser"] = (_doc("https://a.test", "too early", "browser"), "")
    script["stealth"] = (_doc("https://a.test", "too early", "stealth"), "")

    async def blocked(url, approve, timeout=60):
        return CrawledDocument(
            url,
            url,
            "failed",
            "",
            error_message="Blocked: Firecrawl would spend credits and the user did not approve",
            metadata={
                "fetched_via": "firecrawl",
                "blocked": True,
                "approval_reason": "1460 used.",
            },
        )

    monkeypatch.setattr(firecrawl_tier, "scrape", blocked)
    doc = await fetch_chain.fetch("https://a.test")
    assert doc.status == "failed" and doc.metadata["incomplete"] is True
    assert (
        doc.metadata["approval_reason"] == "1460 used."
        and doc.metadata["blocked"] is True
    )
    assert "Firecrawl was not approved" in doc.error_message
    assert doc.markdown == LONG


async def test_shell_then_thin_browser_tries_stealth(tiers):
    calls, script = tiers
    script["http"] = (_doc("https://a.test", LONG, "http"), SHELL_HTML)
    script["browser"] = (_doc("https://a.test", "too early", "browser"), "")
    script["stealth"] = (_doc("https://a.test", LONG + " all listings", "stealth"), "")
    doc = await fetch_chain.fetch("https://a.test")
    assert calls == ["http", "browser", "stealth"]
    assert doc.metadata["fetched_via"] == "stealth"


async def test_incomplete_fallback_is_flagged_and_not_cached(tiers, monkeypatch):
    calls, script = tiers
    monkeypatch.setenv("FETCH_CACHE_TTL", "3600")
    script["http"] = (_doc("https://a.test/inc", LONG, "http"), SHELL_HTML)
    script["browser"] = (_doc("https://a.test/inc", "too early", "browser"), "")
    script["stealth"] = RuntimeError("stealth crashed")
    doc = await fetch_chain.fetch("https://a.test/inc")
    assert doc.status == "failed" and doc.metadata["incomplete"] is True
    assert doc.error_message.startswith("Incomplete page: script shell")
    await fetch_chain.fetch("https://a.test/inc")
    assert calls.count("http") == 2  # not served from cache


PAGE_WITH_GRID = (
    "<html><body><p>Intro paragraph.</p><ul>"
    + "".join(
        f"<li>Product {i} - multimeter model {i} £{i}.99</li>" for i in range(200)
    )
    + "</ul></body></html>"
)


async def test_low_coverage_http_text_goes_to_browser(tiers):
    calls, script = tiers
    script["http"] = (_doc("https://a.test", LONG, "http"), PAGE_WITH_GRID)
    script["browser"] = (_doc("https://a.test", LONG * 6, "browser"), "")
    doc = await fetch_chain.fetch("https://a.test")
    assert calls == ["http", "browser"]
    assert "partial text" in doc.metadata["tiers_tried"][0]


async def test_full_coverage_http_text_stays(tiers):
    calls, script = tiers
    full = "word " * 200
    script["http"] = (
        _doc("https://a.test", full * 3, "http"),
        f"<html><p>{full}</p></html>",
    )
    await fetch_chain.fetch("https://a.test")
    assert calls == ["http"]


async def test_big_page_with_real_text_is_not_a_shell(tiers):
    calls, script = tiers
    # 200 KB of scripts, but the body shows the text that was extracted.
    html = SHELL_HTML.replace("<h1>Search</h1>", "<p>" + "word " * 5000 + "</p>")
    script["http"] = (_doc("https://a.test", "word " * 5000, "http"), html)
    await fetch_chain.fetch("https://a.test")
    assert calls == ["http"]


async def test_challenge_page_escalates_to_stealth(tiers):
    calls, script = tiers
    wall = "<title>Just a moment...</title> challenge-platform"
    script["http"] = (_doc("https://a.test", "Just a moment...", "http"), wall)
    script["browser"] = (_doc("https://a.test", "Just a moment...", "browser"), wall)
    script["stealth"] = (_doc("https://a.test", LONG, "stealth"), "")
    doc = await fetch_chain.fetch("https://a.test")
    assert calls == ["http", "browser", "stealth"]
    assert doc.metadata["fetched_via"] == "stealth"


async def test_cache_returns_page_without_fetching(tiers, monkeypatch):
    calls, script = tiers
    monkeypatch.setenv("FETCH_CACHE_TTL", "3600")
    script["http"] = (_doc("https://a.test/x", LONG, "http"), "")
    await fetch_chain.fetch("https://a.test/x#frag")
    doc = await fetch_chain.fetch("https://A.test/x")
    assert calls == ["http"]
    assert doc.metadata["from_cache"] is True
    fresh = await fetch_chain.fetch("https://a.test/x", fresh=True)
    assert calls == ["http", "http"]
    assert not fresh.metadata.get("from_cache")


def _firecrawl_transport(used: int, plan: int = 5000, scrapes: list | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/team/credit-usage"):
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {"remainingCredits": plan - used, "planCredits": plan},
                },
            )
        if request.url.path.endswith("/scrape"):
            if scrapes is not None:
                scrapes.append(request)
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {"markdown": LONG, "metadata": {"url": "https://a.test"}},
                },
            )
        return httpx.Response(404)

    return httpx.MockTransport(handler)


async def _scrape(used: int, approve, scrapes: list):
    async with httpx.AsyncClient(
        transport=_firecrawl_transport(used, scrapes=scrapes)
    ) as c:
        return await firecrawl_tier.scrape("https://a.test", approve, client=c)


async def test_firecrawl_under_threshold_does_not_ask(monkeypatch):
    monkeypatch.setenv("FIRECRAWL_API_KEY", "k")
    asked: list[str] = []

    async def approve(prompt):
        asked.append(prompt)
        return "no"

    scrapes: list = []
    doc = await _scrape(1449, approve, scrapes)
    assert doc.status == "success" and asked == [] and len(scrapes) == 1


async def test_firecrawl_at_threshold_asks_and_respects_no(monkeypatch):
    monkeypatch.setenv("FIRECRAWL_API_KEY", "k")
    asked: list[str] = []

    async def approve(prompt):
        asked.append(prompt)
        return "no"

    scrapes: list = []
    doc = await _scrape(1450, approve, scrapes)
    assert doc.status == "failed" and doc.metadata["blocked"] is True
    assert "1450" in asked[0] and scrapes == []


async def test_firecrawl_without_approver_is_blocked(monkeypatch):
    monkeypatch.setenv("FIRECRAWL_API_KEY", "k")
    scrapes: list = []
    doc = await _scrape(3000, None, scrapes)
    assert doc.metadata["blocked"] is True and scrapes == []


async def test_firecrawl_grant_is_silent_until_its_ceiling(monkeypatch):
    monkeypatch.setenv("FIRECRAWL_API_KEY", "k")
    monkeypatch.setenv("FIRECRAWL_GRANT_CREDITS", "50")
    asked: list[str] = []

    async def approve(prompt):
        asked.append(prompt)
        return "grant"

    scrapes: list = []
    assert (await _scrape(1460, approve, scrapes)).status == "success"
    assert (await _scrape(1509, approve, scrapes)).status == "success"
    assert len(asked) == 1
    # ceiling 1460 + 50 reached: asks again, and grants a fresh 50
    assert (await _scrape(1510, approve, scrapes)).status == "success"
    assert len(asked) == 2 and "used up" in asked[1]
    assert (await _scrape(1559, approve, scrapes)).status == "success"
    assert len(asked) == 2 and len(scrapes) == 4


async def test_firecrawl_grant_ceiling_reached_and_declined_blocks(monkeypatch):
    monkeypatch.setenv("FIRECRAWL_API_KEY", "k")
    answers = iter(["grant", "no"])

    async def approve(prompt):
        return next(answers)

    scrapes: list = []
    assert (await _scrape(1450, approve, scrapes)).status == "success"
    doc = await _scrape(1550, approve, scrapes)
    assert doc.metadata["blocked"] is True and len(scrapes) == 1


async def test_firecrawl_grant_dropped_when_usage_resets(monkeypatch):
    monkeypatch.setenv("FIRECRAWL_API_KEY", "k")
    asked: list[str] = []

    async def approve(prompt):
        asked.append(prompt)
        return "grant" if len(asked) == 1 else "no"

    scrapes: list = []
    assert (await _scrape(1450, approve, scrapes)).status == "success"
    assert firecrawl_tier._grant == (1450, 1550)
    # new billing period: usage back under the threshold, no prompt, grant gone
    assert (await _scrape(10, approve, scrapes)).status == "success"
    assert firecrawl_tier._grant is None
    # so reaching the threshold again asks instead of riding the old grant
    assert (await _scrape(1460, approve, scrapes)).metadata["blocked"] is True
    assert len(asked) == 2


async def test_firecrawl_usage_api_failure_counts_as_needing_approval(monkeypatch):
    monkeypatch.setenv("FIRECRAWL_API_KEY", "k")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"success": False})

    asked: list[str] = []

    async def approve(prompt):
        asked.append(prompt)
        return "no"

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        doc = await firecrawl_tier.scrape("https://a.test", approve, client=c)
    assert doc.metadata["blocked"] is True
    assert "Could not read" in asked[0]


async def test_firecrawl_only_when_free_tiers_return_nothing(tiers, monkeypatch):
    calls, script = tiers
    script["http"] = RuntimeError("boom")
    script["browser"] = (
        _doc("https://a.test", "", "browser", "failed", "HTTP 403"),
        "",
    )
    script["stealth"] = (
        _doc("https://a.test", "", "stealth", "failed", "HTTP 403"),
        "",
    )
    paid: list[str] = []

    async def fake_scrape(url, approve, timeout=60):
        paid.append(url)
        return _doc(url, LONG, "firecrawl")

    monkeypatch.setattr(firecrawl_tier, "scrape", fake_scrape)
    doc = await fetch_chain.fetch("https://a.test")
    assert calls == ["http", "browser", "stealth"] and paid == ["https://a.test"]
    assert doc.metadata["fetched_via"] == "firecrawl"


async def test_firecrawl_skipped_when_a_free_tier_had_content(tiers, monkeypatch):
    calls, script = tiers
    script["http"] = (_doc("https://a.test", "short but real", "http"), "")
    script["browser"] = (
        _doc("https://a.test", "", "browser", "failed", "HTTP 403"),
        "",
    )
    script["stealth"] = (
        _doc("https://a.test", "", "stealth", "failed", "HTTP 403"),
        "",
    )
    paid: list[str] = []

    async def fake_scrape(url, approve, timeout=60):
        paid.append(url)
        return _doc(url, LONG, "firecrawl")

    monkeypatch.setattr(firecrawl_tier, "scrape", fake_scrape)
    doc = await fetch_chain.fetch("https://a.test")
    assert paid == [] and doc.markdown == "short but real"


async def test_not_found_stops_the_chain(tiers):
    calls, script = tiers
    gone = _doc("https://a.test", "Not Found", "http", "failed", "HTTP 404")
    gone.metadata["status_code"] = 404
    script["http"] = (gone, "")
    doc = await fetch_chain.fetch("https://a.test")
    assert calls == ["http"]
    assert doc.status == "failed" and doc.error_message == "HTTP 404"


def test_json_and_xml_pass_through_raw():
    import types

    resp = types.SimpleNamespace(
        status=200,
        url="https://api.test/x",
        headers={"content-type": "application/json; charset=utf-8"},
        body=b'{"a": [1, 2]}',
        encoding="utf-8",
    )
    doc, _ = fetch_chain._doc_from_scrapling("https://api.test/x", resp, "http")
    assert doc.status == "success"
    assert '"a"' in doc.markdown and "\\[" not in doc.markdown
    resp.headers = {"content-type": "application/atom+xml"}
    resp.body = b"<feed><title>x</title></feed>"
    doc, _ = fetch_chain._doc_from_scrapling("https://api.test/x", resp, "http")
    assert doc.markdown == "<feed><title>x</title></feed>"


async def test_browser_tier_treats_http_errors_as_failure(monkeypatch):
    import crawler

    async def fake_crawl(url, config=None, timeout=None):
        return CrawledDocument(
            request_url=url,
            final_url=url,
            status="success",
            markdown="Cloudflare error 526 page " * 50,
            metadata={"status_code": 526},
        )

    monkeypatch.setattr(crawler, "crawl_page_async", fake_crawl)
    doc, _ = await fetch_chain._tier_browser("https://a.test", 5)
    assert doc.status == "failed" and doc.error_message == "HTTP 526"


def test_login_wall_counts_as_blocked():
    assert fetch_chain.looks_blocked("Log in to use old Reddit. To keep Reddit safe...")


def test_long_article_mentioning_cloudflare_is_not_a_challenge():
    text = "Cloudflare says just a moment... " + "x" * 7000
    assert fetch_chain.looks_blocked(text) is False


AMAZON_INTERSTITIAL = (
    "Click the button below to continue shopping\nContinue shopping\n"
    "Conditions of Use & Sale\nPrivacy Notice"
)
AMAZON_503 = (
    "<html><head><title>503 - Service Unavailable Error</title></head>"
    "<body>We're sorry. An error occurred when we tried to process your request.</body></html>"
)


def test_amazon_soft_blocks_count_as_blocked():
    assert fetch_chain.looks_blocked(AMAZON_INTERSTITIAL)
    assert fetch_chain.looks_blocked("", AMAZON_503)


async def test_amazon_interstitial_escalates_past_stealth(tiers):
    calls, script = tiers
    url = "https://www.amazon.co.uk/dp/B083V7N12H"
    script["http"] = (_doc(url, AMAZON_INTERSTITIAL, "http"), "")
    script["browser"] = (_doc(url, AMAZON_INTERSTITIAL, "browser"), "")
    script["stealth"] = (_doc(url, LONG, "stealth"), "")
    doc = await fetch_chain.fetch(url)
    assert calls == ["http", "browser", "stealth"]
    assert doc.status == "success" and doc.metadata["fetched_via"] == "stealth"


def test_vpn_tier_only_with_a_proxy(monkeypatch):
    monkeypatch.delenv("FETCH_TIERS", raising=False)
    monkeypatch.delenv("FETCH_VPN_PROXY", raising=False)
    assert "vpn" not in fetch_chain.configured_tiers()
    monkeypatch.setenv("FETCH_VPN_PROXY", "http://127.0.0.1:25345")
    assert fetch_chain.configured_tiers() == [
        "http",
        "browser",
        "stealth",
        "vpn",
        "local",
        "firecrawl",
    ]


async def test_vpn_tier_after_block_before_firecrawl(tiers, monkeypatch):
    calls, script = tiers
    monkeypatch.setenv("FETCH_TIERS", "http,browser,stealth,vpn,firecrawl")
    monkeypatch.setenv("FETCH_VPN_PROXY", "http://127.0.0.1:25345")
    url = "https://www.amazon.co.uk/s?k=multimeter"
    script["http"] = (_doc(url, "", "http"), AMAZON_503)
    script["browser"] = (_doc(url, "We're sorry", "browser"), AMAZON_503)
    script["stealth"] = (_doc(url, "We're sorry", "stealth"), AMAZON_503)
    script["vpn"] = (_doc(url, LONG, "vpn-http"), "")
    doc = await fetch_chain.fetch(url)
    assert calls == ["http", "browser", "stealth", "vpn"]
    assert doc.metadata["fetched_via"] == "vpn-http"


async def test_vpn_tier_skipped_for_short_real_pages(tiers, monkeypatch):
    calls, script = tiers
    monkeypatch.setenv("FETCH_TIERS", "http,browser,stealth,vpn,firecrawl")
    monkeypatch.setenv("FETCH_VPN_PROXY", "http://127.0.0.1:25345")
    script["http"] = (_doc("https://a.test", "short", "http"), "")
    script["browser"] = (_doc("https://a.test", "still short", "browser"), "")
    doc = await fetch_chain.fetch("https://a.test")
    assert calls == ["http", "browser"]
    assert "vpn: skipped, no tier was blocked" in doc.metadata["tiers_tried"]


async def test_vpn_runner_uses_the_proxy_and_falls_back_to_stealth(monkeypatch):
    seen: list[tuple[str, str | None]] = []
    monkeypatch.setenv("FETCH_VPN_PROXY", "http://127.0.0.1:25345")

    async def http(url, timeout, proxy=None):
        seen.append(("http", proxy))
        return _doc(url, AMAZON_INTERSTITIAL, "http"), ""

    async def stealth(url, timeout, proxy=None):
        seen.append(("stealth", proxy))
        return _doc(url, LONG, "stealth"), ""

    monkeypatch.setattr(fetch_chain, "_tier_http", http)
    monkeypatch.setattr(fetch_chain, "_tier_stealth", stealth)
    doc, _ = await fetch_chain._tier_vpn("https://a.test", 5)
    assert seen == [
        ("http", "http://127.0.0.1:25345"),
        ("stealth", "http://127.0.0.1:25345"),
    ]
    assert doc.metadata["fetched_via"] == "vpn-stealth"


# -- script-loaded content (2026-11-20: tracking pages returned as shells) ----

SHELL = "Recently tracked items\nLoading...\nLoading...\nLoading...\n"
BIG_DOM = "<div></div>" * 20_000


async def test_http_loading_shell_goes_to_browser(tiers):
    calls, script = tiers
    script["http"] = (_doc("https://a.test", SHELL + "word " * 100, "http"), "")
    script["browser"] = (_doc("https://a.test", LONG, "browser"), "")
    doc = await fetch_chain.fetch("https://a.test")
    assert calls == ["http", "browser"]
    assert doc.status == "success" and doc.metadata["fetched_via"] == "browser"
    assert doc.metadata["tiers_tried"][0].startswith("http: loading placeholders")


async def test_thin_http_loading_shell_counts_as_partial(tiers):
    calls, script = tiers
    script["http"] = (_doc("https://a.test", SHELL, "http"), "")
    script["browser"] = (_doc("https://a.test", SHELL, "browser"), "")
    script["stealth"] = (_doc("https://a.test", LONG, "stealth"), "")
    doc = await fetch_chain.fetch("https://a.test")
    assert calls == ["http", "browser", "stealth"]
    assert doc.metadata["fetched_via"] == "stealth"


async def test_browser_shell_tries_stealth_never_firecrawl(tiers, monkeypatch):
    calls, script = tiers
    script["http"] = (_doc("https://a.test", LONG, "http"), "")
    script["browser"] = (_doc("https://a.test", SHELL, "browser"), "")
    script["stealth"] = RuntimeError("Frame was detached")
    paid: list[str] = []

    async def fake_scrape(url, approve, timeout=60):
        paid.append(url)
        return _doc(url, LONG, "firecrawl")

    monkeypatch.setattr(firecrawl_tier, "scrape", fake_scrape)
    monkeypatch.setattr(fetch_chain, "needs_browser", lambda d, h: "partial text")
    doc = await fetch_chain.fetch("https://a.test")
    assert calls == ["http", "browser", "stealth"] and paid == []
    assert "firecrawl: skipped, a free browser loaded the page" in (
        doc.metadata["tiers_tried"]
    )


async def test_rendered_shell_returns_incomplete_and_is_not_cached(tiers, monkeypatch):
    calls, script = tiers
    monkeypatch.setenv("FETCH_CACHE_TTL", "3600")
    chrome = "Need help? " * 50
    script["http"] = (_doc("https://a.test/t#/r/QP1", LONG, "http"), "")
    script["browser"] = (_doc("https://a.test/t#/r/QP1", chrome, "browser"), BIG_DOM)
    script["stealth"] = (_doc("https://a.test/t#/r/QP1", chrome, "stealth"), BIG_DOM)
    doc = await fetch_chain.fetch("https://a.test/t#/r/QP1")
    # A hash route never goes to the http tier: the server never sees it.
    assert calls == ["browser", "stealth"]
    assert doc.status == "failed" and doc.metadata["incomplete"] is True
    assert "script shell" in doc.error_message and doc.markdown == chrome
    assert fetch_chain._get_cache().get("https://a.test/t#/r/QP1") is None


async def test_real_text_from_stealth_beats_an_http_template_shell(tiers):
    calls, script = tiers
    templates = "{{ item.a }} {{ item.b }} {{ item.c }}\n" * 10
    script["http"] = (_doc("https://a.test", templates, "http"), "")
    script["browser"] = (_doc("https://a.test", SHELL, "browser"), "")
    script["stealth"] = (_doc("https://a.test", "Result Pending", "stealth"), "")
    doc = await fetch_chain.fetch("https://a.test")
    assert calls == ["http", "browser", "stealth"]
    assert doc.markdown == "Result Pending" and doc.status == "success"


async def test_explicit_wait_skips_http_and_reaches_the_browsers(tiers):
    from crawler.config import PageWait

    calls, script = tiers
    wait = PageWait(wait_for="text:Delivered", wait_ms=2000)
    script["browser"] = (_doc("https://a.test", LONG, "browser"), "")
    doc = await fetch_chain.fetch("https://a.test", wait=wait, timeout=15)
    assert calls == ["browser"] and doc.status == "success"
    assert script["_kwargs"]["browser"] == {"timeout": 32, "wait": wait}
    assert doc.metadata["tiers_tried"][0] == (
        "http: skipped, wait_for/wait_ms needs a browser"
    )


def test_settle_cap_fits_inside_the_tier_timeout():
    from crawler.config import SETTLE_CAP_MS, PageWait

    assert fetch_chain.settle_cap_ms(30) == SETTLE_CAP_MS
    assert fetch_chain.settle_cap_ms(10) == 4000
    assert fetch_chain.settle_cap_ms(60, PageWait(wait_ms=5000)) == SETTLE_CAP_MS + 5000
    assert fetch_chain.browser_timeout(15) == 30


# --- B1: documents and binary bodies are not pages ----------------------------------


def _scrapling_resp(url: str, ctype: str, body: bytes, status: int = 200):
    import types

    return types.SimpleNamespace(
        status=status,
        url=url,
        headers={"content-type": ctype} if ctype else {},
        body=body,
        encoding="utf-8",
        html_content=body.decode("utf-8", errors="replace"),
    )


def _docx_bytes() -> bytes:
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>" * 400)
        zf.writestr("word/document.xml", "<w:document>" + "text " * 2000 + "</w:document>")
    return buf.getvalue()


@pytest.mark.parametrize(
    "ctype",
    [
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/octet-stream",
        "",
    ],
)
def test_docx_bytes_are_a_document_not_a_page(ctype):
    url = "https://gov.test/media/Risk_assessment_template.docx"
    doc, html = fetch_chain._doc_from_scrapling(url, _scrapling_resp(url, ctype, _docx_bytes()), "http")
    assert doc.status == "failed"
    assert doc.metadata["document"] == "office"
    assert doc.markdown == "" and html == ""
    assert "PK" not in (doc.error_message or "")


@pytest.mark.parametrize("ctype", ["application/pdf", "application/octet-stream", "binary/octet-stream", ""])
def test_pdf_without_pdf_in_the_url_is_a_document(ctype):
    url = "https://arxiv.test/pdf/1706.03762"
    resp = _scrapling_resp(url, ctype, b"%PDF-1.5\n%\xe2\xe3\xcf\xd3\n1 0 obj\n<<>>\nendobj\n" + b"\x00" * 50)
    doc, _ = fetch_chain._doc_from_scrapling(url, resp, "http")
    assert doc.status == "failed" and doc.metadata["document"] == "pdf"


@pytest.mark.parametrize(
    "ctype, body",
    [
        ("image/png", b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"),
        ("application/zip", b"PK\x03\x04\x14\x00\x00\x00"),
        ("application/octet-stream", b"\x7fELF\x02\x01\x01\x00\x00\x00"),
        ("", b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\x03"),
    ],
)
def test_other_binary_bodies_fail_without_garbage(ctype, body):
    url = "https://files.test/download"
    doc, _ = fetch_chain._doc_from_scrapling(url, _scrapling_resp(url, ctype, body * 100), "http")
    assert doc.status == "failed"
    assert "binary content" in doc.error_message
    assert "document" not in doc.metadata
    assert doc.markdown == ""


def test_text_and_html_are_still_pages():
    url = "https://a.test/page"
    html = ("<html><body><article><p>" + "Readable words here. " * 80 + "</p></article></body></html>").encode()
    doc, _ = fetch_chain._doc_from_scrapling(url, _scrapling_resp(url, "text/html; charset=utf-8", html), "http")
    assert doc.status == "success" and "Readable words" in doc.markdown
    doc, _ = fetch_chain._doc_from_scrapling(url, _scrapling_resp(url, "application/octet-stream", b"plain words " * 50), "http")
    assert doc.status == "success"


def test_error_status_is_still_an_http_error_not_a_document():
    url = "https://a.test/missing.pdf"
    doc, _ = fetch_chain._doc_from_scrapling(url, _scrapling_resp(url, "application/pdf", b"%PDF-1.4", 404), "http")
    assert doc.error_message == "HTTP 404"
