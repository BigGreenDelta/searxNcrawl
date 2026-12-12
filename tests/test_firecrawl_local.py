"""Firecrawl Local tier: loopback only, cloud hand-off off, document rules, log."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone

import pytest

from crawler import firecrawl_local


# --- where it may connect ---------------------------------------------------------


@pytest.mark.parametrize(
    "value, expected",
    [
        ("", "http://127.0.0.1:3002"),
        ("http://127.0.0.1:3002/", "http://127.0.0.1:3002"),
        ("http://localhost:4000", "http://localhost:4000"),
        ("http://[::1]:3002", "http://[::1]:3002"),
        ("http://127.1.2.3:3002", "http://127.1.2.3:3002"),
        ("off", None),
        ("OFF", None),
        ("https://api.firecrawl.dev/v2", None),
        ("http://10.0.0.5:3002", None),
        ("http://firecrawl.local:3002", None),
        ("https://127.0.0.1:3002", None),
    ],
)
def test_base_url_is_loopback_only(monkeypatch, value, expected):
    monkeypatch.setenv("FIRECRAWL_LOCAL_URL", value)
    firecrawl_local.reset()
    assert firecrawl_local.base_url() == expected


def test_real_clients_ignore_proxy_environment():
    client = firecrawl_local._client(5)
    try:
        assert client._trust_env is False
        assert client.follow_redirects is False
    finally:
        import asyncio

        asyncio.run(client.aclose())
    with firecrawl_local._sync_client(5) as sync:
        assert sync._trust_env is False


# --- the cloud check ------------------------------------------------------------------


async def test_cloud_off_service_is_used(fake_local):
    assert await firecrawl_local.ready() is None
    methods = [(r.method, r.url.path) for r in fake_local.requests]
    assert methods == [("GET", "/health"), ("OPTIONS", "/v2/search")]


async def test_cloud_on_service_is_refused(fake_local, caplog):
    fake_local.cloud = "auto"
    fake_local.page("https://example.org/a.pdf", fixture="docx")
    why = await firecrawl_local.ready()
    assert why is not None and "cloud hand-off is on" in why
    assert await firecrawl_local.scrape("https://example.org/a.pdf", timeout=5) is None
    assert fake_local.scrapes() == []
    assert any("refused" in r.message for r in caplog.records)


async def test_search_only_mode_is_refused_too(fake_local):
    fake_local.cloud = "search"
    assert "cloud hand-off is on" in (await firecrawl_local.ready() or "")


async def test_not_firecrawl_local_is_refused(fake_local, monkeypatch):
    import httpx

    def other(request):
        return httpx.Response(200, json={"status": "ok"})

    transport = httpx.MockTransport(other)
    monkeypatch.setattr(
        firecrawl_local, "_client", lambda t: httpx.AsyncClient(transport=transport)
    )
    assert "not Firecrawl Local" in (await firecrawl_local.ready() or "")


async def test_service_down_is_skipped_and_remembered(fake_local, monkeypatch):
    fake_local.running = False
    clock = [100.0]
    monkeypatch.setattr(firecrawl_local, "_clock", lambda: clock[0])
    assert await firecrawl_local.scrape("https://example.org/a.pdf", timeout=5) is None
    probes = len(fake_local.requests)
    assert probes == 1  # one refused /health
    # Within the down TTL nobody knocks again.
    assert await firecrawl_local.scrape("https://example.org/b.pdf", timeout=5) is None
    assert len(fake_local.requests) == probes
    # It comes back: after the TTL it is probed again, cloud check included.
    fake_local.running = True
    clock[0] += firecrawl_local._DOWN_TTL_S + 1
    assert await firecrawl_local.ready() is None
    assert [r.url.path for r in fake_local.requests[probes:]] == ["/health", "/v2/search"]


async def test_restart_with_cloud_on_is_caught_while_up(fake_local, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(firecrawl_local, "_clock", lambda: clock[0])
    assert await firecrawl_local.ready() is None
    fake_local.cloud = "auto"
    clock[0] += firecrawl_local._UP_TTL_S + 1
    assert "cloud hand-off is on" in (await firecrawl_local.ready() or "")


async def test_connection_refused_mid_use_marks_down(fake_local):
    assert await firecrawl_local.ready() is None
    fake_local.running = False
    assert await firecrawl_local.scrape("https://example.org/a.pdf", timeout=5) is None
    assert firecrawl_local._state.status == "down"


# --- what is sent and read --------------------------------------------------------------


async def test_scrape_posts_only_to_v2_scrape_without_a_key(fake_local, monkeypatch):
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-should-never-travel")
    fake_local.page("https://example.org/doc.docx", fixture="docx")
    result = await firecrawl_local.scrape("https://example.org/doc.docx", timeout=7)
    assert result is not None and result.doc.status == "success"
    scrape = fake_local.scrapes()[0]
    assert scrape.method == "POST"
    assert "authorization" not in {k.lower() for k in scrape.headers}
    assert json.loads(scrape.content) == {
        "url": "https://example.org/doc.docx",
        "formats": ["markdown"],
        "timeout": 7000,
    }
    for request in fake_local.requests:
        assert request.url.host == "127.0.0.1"
        assert "authorization" not in {k.lower() for k in request.headers}
    assert result.engine == "local-document"
    assert result.doc.metadata["fetched_via"] == "local"


async def test_blocked_answer_is_a_failure(fake_local):
    url = "https://example.org/x"
    fake_local.pages[url] = (
        200,
        {
            "success": True,
            "data": {
                "markdown": "Just a moment...",
                "blocked": True,
                "metadata": {"statusCode": 403, "engine": "local-fetch"},
            },
        },
    )
    result = await firecrawl_local.scrape(url, timeout=5)
    assert result.doc.status == "failed"
    assert "blocked" in result.doc.error_message


async def test_api_error_is_a_failure(fake_local):
    url = "https://example.org/broken.pdf"
    fake_local.pages[url] = (
        422,
        {"success": False, "code": "DOCUMENT_PARSE_FAILED", "error": "could not read the PDF"},
    )
    result = await firecrawl_local.scrape(url, timeout=5)
    assert result.doc.status == "failed"
    assert "422" in result.doc.error_message and "could not read" in result.doc.error_message


# --- document rule ------------------------------------------------------------------------


def _fixture_result(name: str) -> firecrawl_local.LocalResult:
    body = json.loads(
        (firecrawl_local.Path(__file__).parent / "fixtures" / "firecrawl_local" / f"{name}.json").read_text()
    )
    data = body["data"]
    meta = data["metadata"]
    doc = firecrawl_local.CrawledDocument(
        request_url=meta["url"],
        final_url=meta["url"],
        status="success",
        markdown=data["markdown"],
        metadata={},
    )
    return firecrawl_local.LocalResult(
        doc, engine=meta["engine"], warning=data.get("warning") or "", pages=meta.get("numPages")
    )


def test_pdf_with_text_passes():
    assert firecrawl_local.document_problem(_fixture_result("arxiv")) is None


def test_short_docx_passes_under_the_page_minimum():
    result = _fixture_result("docx")
    assert len(result.doc.markdown) < 400
    assert firecrawl_local.document_problem(result) is None


def test_scanned_pdf_is_rejected():
    result = _fixture_result("scanned")
    assert result.scanned_pages == 3
    assert "scanned PDF (3 of 3" in firecrawl_local.document_problem(result)


def test_low_text_pdf_is_rejected_without_the_warning():
    result = _fixture_result("arxiv")
    result.doc.markdown = "Title page only"
    assert "little text" in firecrawl_local.document_problem(result)


def test_few_scanned_pages_still_pass():
    result = _fixture_result("arxiv")
    result.warning = "2 page(s) of this PDF are scanned images; the local engine has no OCR, so their text is missing."
    assert result.scanned_pages == 2
    assert firecrawl_local.document_problem(result) is None


def test_html_answer_is_not_a_document():
    result = _fixture_result("docx")
    result.engine = "local-fetch"
    assert "not a document" in firecrawl_local.document_problem(result)


# --- starting the service ----------------------------------------------------------------


def test_child_env_drops_keys_and_turns_cloud_off(monkeypatch, tmp_path):
    monkeypatch.setenv("FIRECRAWL_LOCAL_HOME", str(tmp_path))
    env = firecrawl_local.child_env(
        {
            "PATH": "/usr/bin",
            "FIRECRAWL_API_KEY": "fc-secret",
            "FIRECRAWL_API_URL": "https://api.firecrawl.dev",
            "FIRECRAWL_CLOUD": "auto",
            "FIRECRAWL_CLI_CREDENTIALS": "/home/me/.config/firecrawl/creds.json",
            "FIRECRAWL_LOCAL_ALLOW_PRIVATE": "1",
            "HTTPS_PROXY": "http://proxy:8080",
            "OP_SERVICE_ACCOUNT_TOKEN": "ops-secret",
            "SystemRoot": "C:\\Windows",
        }
    )
    assert env["FIRECRAWL_CLOUD"] == "off"
    assert env["FIRECRAWL_LOCAL_BROWSER"] == "never"
    assert env["FIRECRAWL_CLI_CREDENTIALS"] == str(tmp_path / "no-login.json")
    assert not (tmp_path / "no-login.json").exists()
    for gone in (
        "FIRECRAWL_API_KEY", "FIRECRAWL_API_URL", "FIRECRAWL_LOCAL_ALLOW_PRIVATE",
        "HTTPS_PROXY", "OP_SERVICE_ACCOUNT_TOKEN",
    ):
        assert gone not in env
    assert env["PATH"] == "/usr/bin" and env["SystemRoot"] == "C:\\Windows"


def test_service_command_uses_never_mode_and_the_url_port():
    assert firecrawl_local.service_command("fl.exe", "http://127.0.0.1:3010") == [
        "fl.exe", "serve", "--browser", "never", "--host", "127.0.0.1", "--port", "3010",
    ]


def test_startup_starts_the_binary_with_the_clean_env(fake_local, monkeypatch, tmp_path):
    monkeypatch.setenv("FIRECRAWL_LOCAL_BIN", "/opt/fl/firecrawl-local")
    monkeypatch.setenv("FIRECRAWL_LOCAL_HOME", str(tmp_path))
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-secret")
    fake_local.running = False
    started = {}

    class Proc:
        returncode = None

        def poll(self):
            return None

    def popen(cmd, **kwargs):
        started.update(cmd=cmd, **kwargs)
        fake_local.running = True
        return Proc()

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(firecrawl_local.atexit, "register", lambda f: None)
    line = firecrawl_local.startup(wait_s=2)
    assert "on at http://127.0.0.1:3002 (started by this server)" in line
    assert started["cmd"][:4] == ["/opt/fl/firecrawl-local", "serve", "--browser", "never"]
    assert "FIRECRAWL_API_KEY" not in started["env"]
    assert started["env"]["FIRECRAWL_CLOUD"] == "off"
    if firecrawl_local.sys.platform.startswith("linux"):
        assert started["preexec_fn"] is firecrawl_local._die_with_parent
    assert started["stdout"] is not None and started["stdout"] is not subprocess.PIPE
    assert firecrawl_local._state.status == "up"
    firecrawl_local._service = None


def test_startup_adopts_a_running_cloud_off_service(fake_local, monkeypatch):
    monkeypatch.setenv("FIRECRAWL_LOCAL_BIN", "/opt/fl/firecrawl-local")
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("started twice"))
    line = firecrawl_local.startup(wait_s=1)
    assert line.startswith("Firecrawl Local tier: on at") and "started" not in line


def test_startup_reports_a_cloud_on_service_and_leaves_it(fake_local, monkeypatch):
    monkeypatch.setenv("FIRECRAWL_LOCAL_BIN", "/opt/fl/firecrawl-local")
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("must not start"))
    fake_local.cloud = "auto"
    line = firecrawl_local.startup(wait_s=1)
    assert "REFUSED" in line and "cloud hand-off is on" in line
    assert firecrawl_local._state.status == "refused"


def test_startup_without_binary_or_service(fake_local):
    fake_local.running = False
    line = firecrawl_local.startup(wait_s=1)
    assert "not running" in line


def test_startup_off(monkeypatch):
    monkeypatch.setenv("FIRECRAWL_LOCAL_URL", "off")
    assert firecrawl_local.startup() == "Firecrawl Local tier: off"


# --- log ----------------------------------------------------------------------------------


def test_record_and_summary(tmp_path, monkeypatch):
    path = tmp_path / "fl.jsonl"
    monkeypatch.setenv("FIRECRAWL_LOCAL_LOG_PATH", str(path))
    firecrawl_local.record("document", "https://a.example/x.pdf", "ok", seconds=0.4, chars=900)
    firecrawl_local.record(
        "second_opinion", "https://www.amazon.co.uk/dp/B0", "won", seconds=1.7, reason="script shell"
    )
    firecrawl_local.record(
        "second_opinion",
        "https://shop.example/c",
        "lost",
        seconds=0.5,
        reason="partial text (100 of 9000 visible chars)",
        after_seconds=6.2,
        final_tier="browser",
    )
    entries = firecrawl_local.read_entries(path)
    assert [e["outcome"] for e in entries] == ["ok", "won", "lost"]
    assert entries[1]["host"] == "www.amazon.co.uk"
    assert "url" not in entries[1]
    text = firecrawl_local.summary(7, now=datetime.now(timezone.utc))
    assert "- Reads: 1 (ok 1" in text
    assert "- Tries: 2 (won 1, lost 1, error 0); won 50%" in text
    assert "came from: browser 1" in text
    assert "| www.amazon.co.uk | 1 | 1 | 0 | 0 | 1.7 s |" in text


def test_summary_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("FIRECRAWL_LOCAL_LOG_PATH", str(tmp_path / "none.jsonl"))
    assert "Nothing logged" in firecrawl_local.summary(7)


async def test_mcp_tool_reads_the_log(tmp_path, monkeypatch):
    from crawler import mcp_server

    monkeypatch.setenv("FIRECRAWL_LOCAL_LOG_PATH", str(tmp_path / "fl.jsonl"))
    firecrawl_local.record("second_opinion", "https://shop.test/c", "won", seconds=0.8)
    text = await mcp_server.firecrawl_local_log(days=1)
    assert "| shop.test | 1 | 1 | 0 | 0 | 0.8 s |" in text
    with pytest.raises(ValueError):
        await mcp_server.firecrawl_local_log(days=0)
    assert "firecrawl_local_log" in mcp_server.SERVER_INSTRUCTIONS
