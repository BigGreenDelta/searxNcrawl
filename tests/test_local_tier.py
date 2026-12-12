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
