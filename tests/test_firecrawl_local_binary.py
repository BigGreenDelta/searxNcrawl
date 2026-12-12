"""The cloud check and the scanned-PDF signal against a real firecrawl-local.

Opt-in: set FIRECRAWL_LOCAL_TEST_BIN to the binary. Everything stays on
loopback: the binary serves on a free port and reads a PDF from a local
http server. Without the variable these tests are skipped.
"""

from __future__ import annotations

import asyncio
import functools
import http.server
import io
import os
import socket
import subprocess
import threading
import time

import pytest

from crawler import firecrawl_local

BIN = os.getenv("FIRECRAWL_LOCAL_TEST_BIN", "").strip()
pytestmark = pytest.mark.skipif(not BIN, reason="FIRECRAWL_LOCAL_TEST_BIN not set")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _serve(cloud: str, tmp_path, *extra: str):
    port = _free_port()
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "FIRECRAWL_LOCAL_HOME": str(tmp_path),
        "FIRECRAWL_CLI_CREDENTIALS": str(tmp_path / "no-login.json"),
        "FIRECRAWL_CLOUD": cloud,
    }
    proc = subprocess.Popen(
        [BIN, "serve", "--browser", "never", "--port", str(port), *extra],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if firecrawl_local._probe_sync(base)[0] != "down":
            break
        time.sleep(0.1)
    return proc, base


@pytest.fixture
def scanned_pdf_url(tmp_path):
    from PIL import Image, ImageDraw

    pages = []
    for n in range(2):
        image = Image.new("RGB", (800, 1100), "white")
        ImageDraw.Draw(image).text((60, 60), f"scanned page {n}", fill="black")
        pages.append(image)
    buf = io.BytesIO()
    pages[0].save(buf, format="PDF", save_all=True, append_images=pages[1:])
    (tmp_path / "www").mkdir()
    (tmp_path / "www" / "scan.pdf").write_bytes(buf.getvalue())
    handler = functools.partial(
        http.server.SimpleHTTPRequestHandler, directory=str(tmp_path / "www")
    )
    handler.log_message = lambda *a: None
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/scan.pdf"
    server.shutdown()


@pytest.mark.parametrize("cloud, expected", [("off", "up"), ("auto", "refused"), ("search", "refused")])
def test_cloud_check_against_the_binary(tmp_path, cloud, expected):
    proc, base = _serve(cloud, tmp_path)
    try:
        assert firecrawl_local._probe_sync(base)[0] == expected
    finally:
        proc.terminate()
        proc.wait(timeout=5)
    # The check itself never calls the cloud: no install id was written.
    assert not (tmp_path / "install-id").exists()


def test_scanned_pdf_signal_reaches_the_router(tmp_path, monkeypatch, scanned_pdf_url):
    proc, base = _serve("off", tmp_path, "--allow-private")
    monkeypatch.setenv("FIRECRAWL_LOCAL_URL", base)
    firecrawl_local.reset()
    try:
        result = asyncio.run(firecrawl_local.scrape(scanned_pdf_url, timeout=20))
    finally:
        proc.terminate()
        proc.wait(timeout=5)
    assert result is not None and result.engine == "local-pdf"
    assert result.pages == 2 and result.scanned_pages == 2
    assert "scanned PDF (2 of 2" in firecrawl_local.document_problem(result)
