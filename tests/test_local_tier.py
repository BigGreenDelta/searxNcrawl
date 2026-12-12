"""The fetch chain with the Firecrawl Local tier: documents and second opinions.

Firecrawl Local is the fake service from conftest (``fake_local``); the web
tiers are scripted; paid Firecrawl is a recording fake that never leaves.
"""

from __future__ import annotations

import json

import pytest

from crawler import fetch_chain, firecrawl_local, firecrawl_tier
from crawler.document import CrawledDocument

LONG = "word " * 200

PDF_URL = "https://gov.test/media/report.pdf"
ARXIV_URL = "https://arxiv.test/pdf/1706.03762"
DOCX_URL = "https://gov.test/media/Risk_assessment_template.docx"
SCANNED_URL = "https://gov.test/media/scan.pdf"


def _doc(url, markdown, tier, status="success", error=None, **meta):
    return CrawledDocument(
        request_url=url,
        final_url=url,
        status=status,
        markdown=markdown,
        error_message=error,
        metadata={"fetched_via": tier, **meta},
    )


@pytest.fixture
def chain(monkeypatch):
    """Scripted web tiers, a recording paid tier, all tiers configured."""
    calls: list[str] = []
    script: dict = {}

    def make(name):
        async def run(url, timeout, **kwargs):
            calls.append(name)
            outcome = script[name]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        return run

    async def paid(url, approve, *, timeout=60, client=None):
        calls.append("firecrawl")
        outcome = script.get("firecrawl")
        if outcome is None:
            return _doc(url, "", "firecrawl", "failed", "Firecrawl tier disabled")
        return outcome

    monkeypatch.setattr(
        fetch_chain, "_RUNNERS", {n: make(n) for n in ("http", "browser", "stealth", "vpn")}
    )
    monkeypatch.setattr(firecrawl_tier, "scrape", paid)
    monkeypatch.setenv("FETCH_TIERS", "http,browser,stealth,local,firecrawl")
    monkeypatch.setenv("FETCH_MIN_CHARS", "400")
    return calls, script


def _log(tmp_path):
    path = tmp_path / "firecrawl-local.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


# --- documents ---------------------------------------------------------------------------


async def test_pdf_url_is_read_locally_before_paid(chain, fake_local, tmp_path):
    calls, _ = chain
    fake_local.page(PDF_URL, fixture="arxiv")
    doc = await fetch_chain.fetch(PDF_URL)
    assert doc.status == "success"
    assert doc.metadata["fetched_via"] == "local"
    assert doc.metadata["local_engine"] == "local-pdf"
    assert "Attention" in doc.markdown
    assert calls == []  # no http, no browser, no paid
    assert doc.metadata["tiers_tried"][-1] == "local: ok"
    entry = _log(tmp_path)[-1]
    assert entry["kind"] == "document" and entry["outcome"] == "ok" and entry["host"] == "gov.test"
    # Cached like any page.
    again = await fetch_chain.fetch(PDF_URL)
    assert again.metadata.get("from_cache") or again.metadata["fetched_via"] == "local"


async def test_short_docx_passes_its_own_rule(chain, fake_local):
    calls, _ = chain
    fake_local.page(DOCX_URL, fixture="docx")
    doc = await fetch_chain.fetch(DOCX_URL)
    assert doc.status == "success"
    assert len(doc.markdown) < 400
    assert "Risk Assessment Template" in doc.markdown
    assert calls == []


async def test_scanned_pdf_falls_to_paid(chain, fake_local, tmp_path):
    calls, script = chain
    fake_local.page(SCANNED_URL, fixture="scanned")
    script["firecrawl"] = _doc(SCANNED_URL, "OCR text of the scan, short", "firecrawl")
    doc = await fetch_chain.fetch(SCANNED_URL)
    assert calls == ["firecrawl"]
    # Paid documents have no 400-char minimum either.
    assert doc.status == "success" and doc.metadata["fetched_via"] == "firecrawl"
    assert any(t.startswith("local: scanned PDF (3 of 3") for t in doc.metadata["tiers_tried"])
    entry = _log(tmp_path)[-1]
    assert entry["outcome"] == "rejected" and entry["scanned"] == 3


async def test_scanned_pdf_with_paid_declined_returns_local_text_marked(chain, fake_local):
    calls, script = chain
    fake_local.pages[SCANNED_URL] = (
        200,
        {
            "success": True,
            "data": {
                "markdown": "Cover page text " * 20,
                "warning": "3 page(s) of this PDF are scanned images; the local engine has no OCR, so their text is missing.",
                "metadata": {"numPages": 4, "statusCode": 200, "engine": "local-pdf"},
            },
        },
    )
    script["firecrawl"] = _doc(
        SCANNED_URL,
        "",
        "firecrawl",
        "failed",
        "Blocked: Firecrawl would spend credits and the user did not approve",
        blocked=True,
        approval_reason="1450 credits used",
    )
    doc = await fetch_chain.fetch(SCANNED_URL)
    assert doc.status == "failed"
    assert doc.metadata["blocked"] is True
    assert doc.metadata["approval_reason"] == "1450 credits used"
    assert "Cover page text" in doc.markdown
    assert "Text on scanned pages is missing" in doc.error_message


async def test_pdf_without_pdf_in_url_found_by_http_goes_local(chain, fake_local):
    calls, script = chain
    script["http"] = (
        _doc(ARXIV_URL, "", "http", "failed", "document (pdf): needs a document reader", document="pdf"),
        "",
    )
    fake_local.page(ARXIV_URL, fixture="arxiv")
    doc = await fetch_chain.fetch(ARXIV_URL)
    assert calls == ["http"]  # no browser crash on a download, no stealth, no paid
    assert doc.metadata["fetched_via"] == "local"
    assert "browser tiers: skipped, a document needs a document reader" in doc.metadata["tiers_tried"]


async def test_docx_found_by_http_never_returns_zip_bytes(chain, fake_local):
    calls, script = chain
    url = "https://files.test/download?id=7"
    script["http"] = (
        _doc(url, "", "http", "failed", "document (office): needs a document reader", document="office"),
        "",
    )
    fake_local.page(url, fixture="docx")
    doc = await fetch_chain.fetch(url)
    assert doc.status == "success" and "PK" not in doc.markdown[:10]
    assert calls == ["http"]


async def test_service_down_documents_go_to_paid_as_before(chain, fake_local):
    calls, script = chain
    fake_local.running = False
    script["firecrawl"] = _doc(PDF_URL, LONG, "firecrawl")
    doc = await fetch_chain.fetch(PDF_URL)
    assert calls == ["firecrawl"]
    assert doc.metadata["fetched_via"] == "firecrawl"
    assert "local: skipped, Firecrawl Local is not available" in doc.metadata["tiers_tried"]


async def test_cloud_on_service_is_never_used_for_documents(chain, fake_local):
    calls, script = chain
    fake_local.cloud = "auto"
    fake_local.page(PDF_URL, fixture="arxiv")
    script["firecrawl"] = _doc(PDF_URL, LONG, "firecrawl")
    doc = await fetch_chain.fetch(PDF_URL)
    assert fake_local.scrapes() == []
    assert doc.metadata["fetched_via"] == "firecrawl"


async def test_local_tier_left_out_of_fetch_tiers(chain, fake_local, monkeypatch):
    calls, script = chain
    monkeypatch.setenv("FETCH_TIERS", "http,browser,stealth,firecrawl")
    fake_local.page(PDF_URL, fixture="arxiv")
    script["firecrawl"] = _doc(PDF_URL, LONG, "firecrawl")
    await fetch_chain.fetch(PDF_URL)
    assert fake_local.requests == []
    assert calls == ["firecrawl"]


async def test_document_not_found_stops_before_paid(chain, fake_local):
    calls, _ = chain
    fake_local.pages[PDF_URL] = (
        200,
        {"success": True, "data": {"markdown": "", "metadata": {"statusCode": 404, "engine": "local-fetch"}}},
    )
    doc = await fetch_chain.fetch(PDF_URL)
    assert doc.status == "failed" and doc.error_message == "HTTP 404"
    assert calls == []


async def test_html_answer_for_a_pdf_url_goes_to_paid(chain, fake_local):
    calls, script = chain
    fake_local.html(PDF_URL, "Please log in to download this file. " * 30)
    script["firecrawl"] = _doc(PDF_URL, LONG, "firecrawl")
    doc = await fetch_chain.fetch(PDF_URL)
    assert calls == ["firecrawl"]
    assert any("not a document (engine local-fetch)" in t for t in doc.metadata["tiers_tried"])


def test_document_url():
    assert fetch_chain.document_url("https://a.test/x/Report.PDF") == "pdf"
    assert fetch_chain.document_url("https://a.test/x.pdf?download=1") == "pdf"
    assert fetch_chain.document_url("https://a.test/t.docx") == "office"
    assert fetch_chain.document_url("https://a.test/t.xlsx#sheet") == "office"
    assert fetch_chain.document_url("https://a.test/pdf/1706.03762") is None
    assert fetch_chain.document_url("https://a.test/page.html") is None


# --- second opinion ------------------------------------------------------------------------

SHOP_URL = "https://shop.test/category/gpus"
SHELL_HTML = "<html><script>" + "x" * 200_000 + "</script><h1>Search</h1></html>"
FULL_TEXT = "RTX 5090 Founders Edition 1999.99 GBP in stock. " * 80
FULL_HTML = (
    "<html><head><script type=\"application/ld+json\">"
    '{"@type": "Product", "name": "RTX 5090", "offers": {"@type": "Offer", '
    '"price": "1999.99", "priceCurrency": "GBP", "availability": "https://schema.org/InStock"}}'
    "</script></head><body><main><p>" + FULL_TEXT + "</p></main></body></html>"
)


def _shell_http(chain, url=SHOP_URL):
    calls, script = chain
    script["http"] = (_doc(url, LONG, "http"), SHELL_HTML)
    script["browser"] = (_doc(url, LONG + " rendered listings " * 50, "browser"), "")
    return calls, script


async def test_second_opinion_wins_before_any_browser(chain, fake_local, tmp_path):
    calls, _ = _shell_http(chain)
    fake_local.html(SHOP_URL, FULL_TEXT, FULL_HTML)
    doc = await fetch_chain.fetch(SHOP_URL)
    assert calls == ["http"]
    assert doc.status == "success" and doc.metadata["fetched_via"] == "local"
    assert doc.metadata["second_opinion"].startswith("script shell")
    assert doc.metadata["tiers_tried"][-1] == "local: ok (second opinion)"
    # Product facts come from the HTML Firecrawl Local fetched.
    assert doc.markdown.startswith("## Product facts")
    assert "1999.99" in doc.markdown.split("\n\n", 2)[1]
    scrape = json.loads(fake_local.scrapes()[0].content)
    assert scrape["formats"] == ["markdown", "rawHtml"]
    assert scrape["timeout"] == int(firecrawl_local.second_timeout() * 1000)
    entry = _log(tmp_path)[-1]
    assert entry["kind"] == "second_opinion" and entry["outcome"] == "won"
    assert entry["host"] == "shop.test" and entry["trigger"] == "script shell"
    assert entry["local_chars"] > entry["http_chars"]
    assert "after_seconds" not in entry


async def test_second_opinion_loses_and_the_browser_goes_on(chain, fake_local, tmp_path):
    calls, _ = _shell_http(chain)
    # Firecrawl Local sees the same shell: its text is just as thin.
    fake_local.html(SHOP_URL, "Search " * 20, SHELL_HTML)
    doc = await fetch_chain.fetch(SHOP_URL)
    assert calls == ["http", "browser"]
    assert doc.metadata["fetched_via"] == "browser"
    assert any(t.startswith("local: second opinion lost: thin page") for t in doc.metadata["tiers_tried"])
    entry = _log(tmp_path)[-1]
    assert entry["outcome"] == "lost" and entry["final_tier"] == "browser"
    assert entry["reason"].startswith("thin page")
    assert entry["after_seconds"] >= 0


async def test_second_opinion_that_is_a_shell_itself_loses(chain, fake_local, tmp_path):
    calls, _ = _shell_http(chain)
    fake_local.html(SHOP_URL, LONG, SHELL_HTML)
    doc = await fetch_chain.fetch(SHOP_URL)
    assert calls == ["http", "browser"]
    assert _log(tmp_path)[-1]["reason"].startswith("script shell")
    assert doc.metadata["fetched_via"] == "browser"


async def test_second_opinion_with_a_challenge_loses(chain, fake_local, tmp_path):
    calls, _ = _shell_http(chain)
    fake_local.html(SHOP_URL, "Just a moment... verify you are human " * 20, "<html><title>Just a moment...</title></html>")
    await fetch_chain.fetch(SHOP_URL)
    assert calls == ["http", "browser"]
    assert _log(tmp_path)[-1]["reason"] == "challenge page"


async def test_partial_text_gets_a_second_opinion(chain, fake_local):
    calls, script = chain
    visible = "Product name and price line. " * 300
    page = f"<html><body><div>{visible}</div></body></html>"
    script["http"] = (_doc(SHOP_URL, "Cookie banner text. " * 30, "http"), page)
    script["browser"] = (_doc(SHOP_URL, LONG, "browser"), "")
    fake_local.html(SHOP_URL, visible, page)
    doc = await fetch_chain.fetch(SHOP_URL)
    assert calls == ["http"]
    assert doc.metadata["second_opinion"].startswith("partial text")


async def test_loading_shell_skips_the_second_opinion(chain, fake_local):
    calls, script = chain
    script["http"] = (_doc(SHOP_URL, "Loading...\n\nLoading...\n\nPlease wait", "http"), "<html></html>")
    script["browser"] = (_doc(SHOP_URL, LONG, "browser"), "")
    fake_local.html(SHOP_URL, FULL_TEXT, FULL_HTML)
    await fetch_chain.fetch(SHOP_URL)
    assert fake_local.scrapes() == []
    assert calls == ["http", "browser"]


async def test_second_opinion_skipped_silently_when_service_down(chain, fake_local, tmp_path):
    calls, _ = _shell_http(chain)
    fake_local.running = False
    doc = await fetch_chain.fetch(SHOP_URL)
    assert calls == ["http", "browser"]
    assert doc.metadata["fetched_via"] == "browser"
    assert not any(t.startswith("local") for t in doc.metadata["tiers_tried"])
    assert _log(tmp_path) == []


async def test_second_opinion_never_asks_a_cloud_on_service(chain, fake_local):
    calls, _ = _shell_http(chain)
    fake_local.cloud = "auto"
    fake_local.html(SHOP_URL, FULL_TEXT, FULL_HTML)
    doc = await fetch_chain.fetch(SHOP_URL)
    assert fake_local.scrapes() == []
    assert doc.metadata["fetched_via"] == "browser"


async def test_amazon_variants_come_from_the_local_html_without_the_session(chain, fake_local, monkeypatch):
    from crawler import amazon

    url = "https://www.amazon.co.uk/dp/B09B8X9RGM"
    calls, _ = _shell_http(chain, url)
    fake_local.html(url, FULL_TEXT, FULL_HTML)
    monkeypatch.setattr(
        amazon, "session_for", lambda u: amazon.SessionInfo({"session-id": "1"}, True, "")
    )
    seen = {}

    async def variants(doc, html, session=None):
        seen.update(doc=doc, html=html, session=session)

    monkeypatch.setattr(fetch_chain, "_add_amazon_variants", variants)
    doc = await fetch_chain.fetch(url)
    assert calls == ["http"]
    assert seen["doc"] is doc
    assert seen["html"] == FULL_HTML
    assert seen["session"].cookies is None
    assert "local tier sends no session" in seen["session"].why


async def test_no_second_opinion_when_local_is_not_configured(chain, fake_local, monkeypatch):
    monkeypatch.setenv("FETCH_TIERS", "http,browser,stealth,firecrawl")
    calls, _ = _shell_http(chain)
    fake_local.html(SHOP_URL, FULL_TEXT, FULL_HTML)
    await fetch_chain.fetch(SHOP_URL)
    assert fake_local.requests == []
    assert calls == ["http", "browser"]


def test_second_opinion_triggers():
    assert fetch_chain.second_opinion_wanted("script shell (759 chars of text in 963 KB of HTML)")
    assert fetch_chain.second_opinion_wanted("partial text (100 of 9000 visible chars)")
    assert fetch_chain.second_opinion_wanted("Amazon product page without the product (page frame only)")
    assert not fetch_chain.second_opinion_wanted("loading placeholders (2 lines, 10 chars of other text)")
    assert not fetch_chain.second_opinion_wanted("empty app root (0 chars shown in <body>, text only from page metadata)")


async def test_variants_come_from_http_html_when_only_it_has_them(chain, fake_local, monkeypatch):
    from crawler import amazon

    url = "https://www.amazon.co.uk/dp/B06XW46R2R"
    calls, script = chain
    http_html = SHELL_HTML + "<!-- twister -->"
    script["http"] = (_doc(url, LONG, "http"), http_html)
    script["browser"] = (_doc(url, LONG, "browser"), "")
    fake_local.html(url, FULL_TEXT, FULL_HTML)
    session = amazon.SessionInfo({"session-id": "1"}, True, "")
    monkeypatch.setattr(amazon, "session_for", lambda u: session)
    monkeypatch.setattr(amazon, "twister", lambda h: object() if "twister" in h else None)
    seen = {}

    async def variants(doc, html, session=None):
        seen.update(html=html, session=session)

    monkeypatch.setattr(fetch_chain, "_add_amazon_variants", variants)
    doc = await fetch_chain.fetch(url)
    assert doc.metadata["fetched_via"] == "local"
    assert seen["html"] == http_html
    assert seen["session"] is session  # the http fetch's own session


@pytest.mark.parametrize("body", [["not", "a", "dict"], {"success": True, "data": "oops"}, "plain text"])
async def test_garbage_answers_never_break_the_chain(chain, fake_local, body):
    calls, script = _shell_http(chain)
    fake_local.pages[SHOP_URL] = (200, body)
    doc = await fetch_chain.fetch(SHOP_URL)
    assert doc.metadata["fetched_via"] == "browser"
    fake_local.pages[PDF_URL] = (200, body)
    script["firecrawl"] = _doc(PDF_URL, LONG, "firecrawl")
    doc = await fetch_chain.fetch(PDF_URL)
    assert doc.metadata["fetched_via"] == "firecrawl"


async def test_an_exception_in_the_local_tier_is_contained(chain, fake_local, monkeypatch, tmp_path):
    async def boom(*a, **k):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(firecrawl_local, "scrape", boom)
    calls, script = _shell_http(chain)
    doc = await fetch_chain.fetch(SHOP_URL)
    assert doc.metadata["fetched_via"] == "browser"
    assert "local: second opinion failed: RuntimeError" in doc.metadata["tiers_tried"]
    entry = _log(tmp_path)[-1]
    assert entry["outcome"] == "error" and entry["final_tier"] == "browser"
    script["firecrawl"] = _doc(PDF_URL, LONG, "firecrawl")
    doc = await fetch_chain.fetch(PDF_URL)
    assert doc.metadata["fetched_via"] == "firecrawl"
    assert any(t.startswith("local: RuntimeError") for t in doc.metadata["tiers_tried"])
