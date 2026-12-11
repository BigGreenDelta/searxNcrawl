"""Amazon product pages: every variant with its own price.

Fixtures are trimmed copies of real amazon.co.uk pages (logged out) and the
answers of the page's own swatch price call. No test touches the network.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from crawler import amazon, fetch_chain, product_facts, site_sessions
from crawler.document import CrawledDocument

FIX = Path(__file__).parent / "fixtures" / "amazon"
DUSTER_URL = "https://www.amazon.co.uk/dp/B0GC4RH7HT"
TEE_URL = "https://www.amazon.co.uk/dp/B06XW46R2R"
FAKE = "fake-not-a-secret"


def _read(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


DUSTER = _read("air-duster-B0GC4RH7HT.html")
DUSTER_SLOTS = _read("air-duster-slots.txt")
TEE = _read("tee-B06XW46R2R.html")
TEE_SLOTS = _read("tee-slots-batch1.txt")


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.delenv("SITE_SESSIONS", raising=False)

    async def no_sleep(_s):
        return None

    monkeypatch.setattr(amazon, "_sleep", no_sleep)
    monkeypatch.setattr(amazon, "_answers", {})
    monkeypatch.setattr(amazon, "_turns", __import__("weakref").WeakKeyDictionary())

    async def no_network(url, cookies):
        raise AssertionError("a test reached the network")

    monkeypatch.setattr(amazon, "_http_get", no_network)


class Slots:
    """A fake price call: answers from a fixture, records every request."""

    def __init__(self, text: str, status: int = 200):
        self.text, self.status = text, status
        self.urls: list[str] = []
        self.cookies: list = []

    async def __call__(self, url, cookies):
        self.urls.append(url)
        self.cookies.append(cookies)
        return self.status, self.text


def _doc(url: str, html: str) -> CrawledDocument:
    doc = CrawledDocument(
        request_url=url, final_url=url, status="success", markdown="PAGE TEXT", metadata={}
    )
    fetch_chain._add_product_facts(doc, html)
    return doc


# --- twister data ----------------------------------------------------------


def test_one_dimension_family_from_the_page():
    tw = amazon.twister(DUSTER)
    assert tw is not None
    assert tw.labels == ["Colour Name"]
    assert tw.current == "B0GC4RH7HT"
    assert [(v.asin, v.values) for v in tw.variants] == [
        ("B0GC5536J3", ["Zt7400 Violent Turbo Fan-color Box"]),
        ("B0GC4RH7HT", ["Zt7400 Violent Turbo Fan-leather Box"]),
    ]
    assert "parentAsin=B0GC5DYT36" in tw.ajax_params
    assert "landingAsin=B0GC4RH7HT" in tw.ajax_params
    assert tw.prime is False
    states = {v.asin: v.state for v in tw.variants}
    assert states == {"B0GC4RH7HT": "SELECTED", "B0GC5536J3": "AVAILABLE"}


def test_two_dimension_family_one_row_per_combination():
    tw = amazon.twister(TEE)
    assert tw is not None
    assert tw.labels == ["Size", "Colour"]
    assert len(tw.variants) == 36
    assert tw.variants[0].asin == "B071WY2DVN"
    assert tw.variants[0].values == ["XS", "Black"]
    current = next(v for v in tw.variants if v.asin == tw.current)
    assert current.values == ["XL", "White"]


def test_no_twister_data_no_family():
    assert amazon.twister("<html><body><span id='productTitle'>x</span></body></html>") is None


def test_slot_url_is_the_page_own_call():
    url = amazon.slot_url(DUSTER_URL, ["B0GC5536J3"], "B0GC4RH7HT", "&parentAsin=P&isPrime=0")
    assert url == (
        "https://www.amazon.co.uk/gp/product/ajax/twisterDimensionSlotsDefault"
        "?isDimensionSlotsAjax=1&asinList=B0GC5536J3&vs=1&asin=B0GC4RH7HT"
        "&parentAsin=P&isPrime=0&deviceType=web"
    )


def test_parse_slots_reads_price_and_struck_price():
    assert amazon.parse_slots(DUSTER_SLOTS) == {
        "B0GC4RH7HT": ("£17.19", ""),
        "B0GC5536J3": ("£19.09", ""),
    }
    tee = amazon.parse_slots(TEE_SLOTS)
    assert tee["B071WY2DVN"] == ("£17.42", "£20.50")
    assert tee["B0F6NMFKKS"] == ("£21.90", "")


# --- pricing -------------------------------------------------------------


async def test_every_variant_gets_its_price():
    tw = amazon.twister(DUSTER)
    slots = Slots(DUSTER_SLOTS)
    problems = await amazon.price_variants(DUSTER_URL, tw, fetcher=slots)
    assert problems == []
    assert len(slots.urls) == 1
    assert {v.asin: v.price for v in tw.variants} == {
        "B0GC5536J3": "£19.09",
        "B0GC4RH7HT": "£17.19",
    }


async def test_large_family_goes_in_batches_of_eight():
    tw = amazon.twister(TEE)
    slots = Slots(TEE_SLOTS)
    await amazon.price_variants(TEE_URL, tw, fetcher=slots)
    assert len(slots.urls) == 5  # 36 ASINs, 8 per call
    for url in slots.urls:
        asins = url.split("asinList=")[1].split("&")[0].split(",")
        assert 1 <= len(asins) <= amazon.BATCH
    # The selected variant is asked first, so it is never cut.
    assert "B06XW46R2R" in slots.urls[0]


async def test_cap_lists_the_rest_without_a_price(monkeypatch):
    monkeypatch.setattr(amazon, "MAX_PRICED", 8)
    tw = amazon.twister(TEE)
    slots = Slots("")  # answered, but no prices: only the cut stays "not loaded"
    await amazon.price_variants(TEE_URL, tw, fetcher=slots)
    assert len(slots.urls) == 1
    table = amazon.variants_markdown(tw)
    assert "28 variant(s) not priced: only the first 8 are asked for." in table
    assert table.count("| not loaded |") == 28


async def test_failed_price_call_keeps_the_table():
    tw = amazon.twister(DUSTER)
    problems = await amazon.price_variants(DUSTER_URL, tw, fetcher=Slots("", status=503))
    assert problems == ["price call answered HTTP 503"]
    table = amazon.variants_markdown(tw, "In stock", problems)
    assert "| Zt7400 Violent Turbo Fan-color Box | B0GC5536J3 | not loaded |" in table
    assert "Variant prices: price call answered HTTP 503." in table


# --- the sheet -------------------------------------------------------------


async def test_sheet_lists_both_variants_with_prices(monkeypatch):
    slots = Slots(DUSTER_SLOTS)
    monkeypatch.setattr(amazon, "_http_get", slots)
    doc = _doc(DUSTER_URL, DUSTER)
    info = amazon.SessionInfo(None, False, "no Amazon session on this server")
    await fetch_chain._add_amazon_variants(doc, DUSTER, info)
    md = doc.markdown
    lines = md.splitlines()
    assert lines[0] == "## Product facts (from page markup)"
    assert lines[2].startswith(
        "- **Prices and delivery:** logged out (no Amazon session on this server)"
    )
    assert "not Prime dates" in lines[2]
    assert "- **Price:** £17.19" in md
    assert "- **Delivery:** FREE delivery 23 December - 2 January" in md
    assert "| Colour Name | ASIN | Price | Availability |" in md
    assert "| Zt7400 Violent Turbo Fan-color Box | B0GC5536J3 | £19.09 | available |" in md
    assert (
        "| Zt7400 Violent Turbo Fan-leather Box (this page) | B0GC4RH7HT | £17.19 | In stock |"
        in md
    )
    assert md.index("## Variants") < md.index("PAGE TEXT")
    assert doc.metadata["amazon_variants"] == 2
    assert doc.metadata["session"] == amazon.LOGGED_OUT
    assert "no_cache" not in doc.metadata


async def test_other_marketplaces_and_pages_get_no_extra_calls(monkeypatch):
    slots = Slots(DUSTER_SLOTS)
    monkeypatch.setattr(amazon, "_http_get", slots)
    for url in ("https://www.amazon.com/dp/B0GC4RH7HT", "https://www.amazon.co.uk/s?k=fan"):
        doc = CrawledDocument(request_url=url, final_url=url, status="success", markdown="x")
        await fetch_chain._add_amazon_variants(doc, DUSTER, None)
        assert doc.markdown == "x"
    assert slots.urls == []


def test_unit_price_is_not_taken_for_the_price():
    # The pay price's a-offscreen span is blank on newer pages; the unit
    # price (£2.90 / count) used to win.
    facts = product_facts.extract(TEE, TEE_URL)
    assert "- **Price:** £17.42" in facts


# --- the page frame without the product ------------------------------------

SHELL = (
    '<html><body><div id="nav-belt">Hello, sign in</div>'
    '<div id="dp" class="dp"><div id="dp-container"></div></div></body></html>'
)


def test_product_shell_is_sent_to_a_browser():
    assert amazon.product_shell(DUSTER_URL, SHELL)
    assert not amazon.product_shell(DUSTER_URL, DUSTER)
    assert not amazon.product_shell("https://example.test/dp/B0GC4RH7HT", SHELL)
    doc = CrawledDocument(request_url=DUSTER_URL, final_url=DUSTER_URL, status="success", markdown="x" * 4000)
    assert "Amazon product page without the product" in fetch_chain.needs_browser(doc, SHELL)


# --- sessions --------------------------------------------------------------


def test_login_read_from_the_page_greeting():
    assert amazon.page_login(DUSTER) == amazon.LOGGED_OUT
    signed_in = '<span id="nav-link-accountList-nav-line-1" class="x">Hello, Sam</span>'
    assert amazon.page_login(signed_in) == amazon.LOGGED_IN
    assert amazon.page_login("<html></html>") is None


def test_session_lines():
    assert amazon.session_line(amazon.LOGGED_IN, True, None) == (
        "- **Prices and delivery:** your own, logged in with your Amazon session (Prime)."
    )
    expired = amazon.SessionInfo(None, True, "the saved Amazon login has expired")
    line = amazon.session_line(amazon.LOGGED_OUT, False, expired)
    assert "logged out (the saved Amazon login has expired)" in line


def test_no_session_configured():
    info = amazon.session_for(DUSTER_URL)
    assert info is not None and info.cookies is None and not info.configured
    assert amazon.session_for("https://example.test/") is None
    assert fetch_chain._cache_variant(DUSTER_URL, True) == ""


def test_configured_session_sends_only_amazon_uk_cookies(monkeypatch):
    monkeypatch.setenv("SITE_SESSIONS", "amazon=op://v/i/f")
    cookies = [
        {"name": "at-acbuk", "value": FAKE, "domain": ".amazon.co.uk", "path": "/", "expires": -1},
        {"name": "session-id", "value": FAKE, "domain": ".amazon.co.uk", "path": "/", "expires": -1},
    ]
    monkeypatch.setattr(
        site_sessions, "get", lambda name: (site_sessions.Session(name, cookies), None)
    )
    info = amazon.session_for(DUSTER_URL)
    assert info.configured and info.cookies == {"at-acbuk": FAKE, "session-id": FAKE}
    assert FAKE not in repr(info)
    assert fetch_chain._cache_variant(DUSTER_URL, True) == "session"


def test_session_without_known_login_cookie_is_still_sent(monkeypatch):
    # The login cookie names are unconfirmed: the page greeting decides.
    monkeypatch.setenv("SITE_SESSIONS", "amazon=op://v/i/f")
    cookies = [
        {"name": "session-id", "value": FAKE, "domain": ".amazon.co.uk", "path": "/", "expires": -1},
        {"name": "other", "value": FAKE, "domain": ".example.test", "path": "/", "expires": -1},
    ]
    monkeypatch.setattr(
        site_sessions, "get", lambda name: (site_sessions.Session(name, cookies), None)
    )
    info = amazon.session_for(DUSTER_URL)
    assert info.configured and info.cookies == {"session-id": FAKE}
    assert "expired" in info.why


async def test_fetch_sends_session_cookies_and_labels_a_logged_out_sheet(monkeypatch):
    monkeypatch.setenv("SITE_SESSIONS", "amazon=op://v/i/f")
    monkeypatch.setenv("FETCH_TIERS", "http")
    cookies = [{"name": "at-acbuk", "value": FAKE, "domain": ".amazon.co.uk", "path": "/", "expires": -1}]
    monkeypatch.setattr(
        site_sessions, "get", lambda name: (site_sessions.Session(name, cookies), None)
    )
    slots = Slots(DUSTER_SLOTS)
    monkeypatch.setattr(amazon, "_http_get", slots)
    seen: dict = {}

    async def http(url, timeout, **kwargs):
        seen.update(kwargs)
        doc = CrawledDocument(
            request_url=url, final_url=url, status="success",
            markdown="word " * 200, metadata={"fetched_via": "http", "status_code": 200},
        )
        return doc, DUSTER

    monkeypatch.setattr(fetch_chain, "_RUNNERS", {"http": http})
    doc = await fetch_chain.fetch(DUSTER_URL)
    assert seen["cookies"] == {"at-acbuk": FAKE}
    assert slots.cookies == [{"at-acbuk": FAKE}]
    # The page still greets a signed-out shopper: the sheet says so, and is not kept.
    assert "logged out (the Amazon session was not accepted)" in doc.markdown
    assert doc.metadata["no_cache"] is True
    assert "| B0GC5536J3 | £19.09 |" in doc.markdown


async def test_price_calls_wait_their_turn(monkeypatch):
    waits: list[float] = []

    async def sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(amazon, "_sleep", sleep)
    monkeypatch.setattr(amazon, "_clock", lambda: 100.0)
    monkeypatch.setattr(amazon, "_uniform", lambda low, high: 1.0)
    tw = amazon.twister(TEE)
    await amazon.price_variants(TEE_URL, tw, fetcher=Slots(""))
    assert waits == [1.0] * 4  # five calls, a gap before each but the first


async def test_answers_are_reused_for_a_while():
    slots = Slots(DUSTER_SLOTS)
    await amazon.price_variants(DUSTER_URL, amazon.twister(DUSTER), fetcher=slots)
    again = amazon.twister(DUSTER)
    await amazon.price_variants(DUSTER_URL, again, fetcher=slots)
    assert len(slots.urls) == 1
    assert {v.asin: v.price for v in again.variants}["B0GC5536J3"] == "£19.09"
    # A logged-in sheet never takes a logged-out answer.
    await amazon.price_variants(
        DUSTER_URL, amazon.twister(DUSTER), cookies={"a": FAKE}, fetcher=slots
    )
    assert len(slots.urls) == 2


async def test_non_product_page_gets_no_header(monkeypatch):
    slots = Slots(DUSTER_SLOTS)
    monkeypatch.setattr(amazon, "_http_get", slots)
    doc = CrawledDocument(
        request_url=DUSTER_URL, final_url=DUSTER_URL, status="success", markdown="Continue shopping"
    )
    await fetch_chain._add_amazon_variants(doc, "<html><body>Continue shopping</body></html>", None)
    assert doc.markdown == "Continue shopping"
    assert "session" not in doc.metadata
    assert slots.urls == []


async def test_only_the_returned_page_is_priced(monkeypatch):
    # http is turned down (here as a soft block), the browser returns the
    # page: one round of price calls, not one per tier.
    monkeypatch.setenv("FETCH_TIERS", "http,browser")
    monkeypatch.setenv("FETCH_MIN_CHARS", "400")
    slots = Slots(DUSTER_SLOTS)
    monkeypatch.setattr(amazon, "_http_get", slots)

    def tier(name: str, markdown: str):
        async def run(url, timeout, **kwargs):
            doc = CrawledDocument(
                request_url=url, final_url=url, status="success",
                markdown=markdown, metadata={"fetched_via": name, "status_code": 200},
            )
            return doc, DUSTER

        return run

    monkeypatch.setattr(
        fetch_chain,
        "_RUNNERS",
        {
            "http": tier("http", "Click the button below to continue shopping"),
            "browser": tier("browser", "word " * 200),
        },
    )
    doc = await fetch_chain.fetch(DUSTER_URL)
    assert doc.metadata["fetched_via"] == "browser"
    assert len(slots.urls) == 1
    assert doc.markdown.count("## Variants") == 1
    assert "| B0GC5536J3 | £19.09 |" in doc.markdown
