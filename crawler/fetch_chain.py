"""Tiered page fetching: cheapest route first, paid route last.

    1. http      Scrapling HTTP fetch with a browser TLS fingerprint, text via
                 trafilatura. No browser, well under a second.
    2. browser   Crawl4AI + Chromium (the upstream searxNcrawl crawler), for
                 pages that need JavaScript.
    3. stealth   Scrapling StealthyFetcher (patched Chromium, Cloudflare
                 Turnstile/interstitial solving), for bot walls.
    4. vpn       Optional (``FETCH_VPN_PROXY``): http, then stealth, through a
                 VPN exit, only after a tier hit a block or challenge. A soft
                 block is usually on this IP, so a different one gets through.
    5. firecrawl Paid, behind the spending guard in ``firecrawl_tier``.

A tier's result is accepted when it is not a challenge page and has at least
``FETCH_MIN_CHARS`` characters of Markdown. Successful results are cached.

Site routes (``site_routes``) go first for the URLs they know, such as
Thingiverse thing pages. A route that fails hands over to the tiers.

An http result that is a script shell (a big HTML document whose readable text
is a tiny fraction of it, like a store search page that loads its listings with
JavaScript), whose body shows no text at all (an app root that only scripts
fill, the text coming from JSON-LD and meta tags), or whose extracted text is
a small share of the text the page shows (a category page reduced to its
intro paragraph), is kept only as a
fallback: the browser tier gets a go, and stealth too if the browser comes
back thin. If nothing beats it, it is returned with a warning.

Environment:
    FETCH_MIN_CHARS: shortest Markdown accepted as a real page (default 400)
    FETCH_TIERS: comma-separated tiers to use, in order (default all; vpn
        only when FETCH_VPN_PROXY is set)
    FETCH_VPN_PROXY: proxy URL of a VPN exit for the vpn tier, for example
        http://127.0.0.1:25345 from wireproxy (unset: no vpn tier)
    FETCH_SHELL_RATIO: text/HTML ratio under which a big http page counts as a
        script shell (default 0.01; 0 turns the check off)
    FETCH_MIN_COVERAGE: extracted/visible text share under which an http page
        counts as partial (default 0.25; 0 turns the check off)
"""

from __future__ import annotations

import logging
import os
import re
import time
from typing import Any, Awaitable, Callable, Iterable, List, Optional

from .config import PLACEHOLDER_PATTERNS, SETTLE_CAP_MS, TEMPLATE_PATTERN, PageWait
from .document import CrawledDocument
from .chromium_profile import seeded_profile, stealth_profile_kwargs
from .fetch_cache import FetchCache
from . import firecrawl_local, firecrawl_tier, page_pacing

LOGGER = logging.getLogger(__name__)

ALL_TIERS = ("http", "browser", "stealth", "vpn", "local", "firecrawl")
FREE_TIERS = ("http", "browser", "stealth", "vpn", "local")
DEFAULT_MIN_CHARS = 400

# Phrases that only appear on bot-wall / challenge pages. Checked on short
# pages only, so an article that mentions Cloudflare is not mistaken for one.
_CHALLENGE_MARKERS = (
    "just a moment...",
    "checking your browser",
    "cf-browser-verification",
    "challenge-platform",
    "attention required! | cloudflare",
    "enable javascript and cookies to continue",
    "please enable js and disable any ad blocker",
    "verify you are human",
    "are you a robot",
    "px-captcha",
    "captcha-delivery.com",
    "access denied",
    "request unsuccessful. incapsula",
    "pardon our interruption",
    # AliExpress / Alibaba slider CAPTCHA, served after a burst of searches.
    "captcha verification",
    "drag the slider to verify",
    "slide to verify",
    "_____tmd_____/punish",
    # Amazon soft blocks after many fetches from one IP: a "continue shopping"
    # interstitial on product pages, a 503 page (served as HTTP 200) on search.
    "click the button below to continue shopping",
    "an error occurred when we tried to process your request",
    "503 - service unavailable error",
    # Login walls: the page exists but is not readable without an account.
    "log in to use old reddit",
    "log in to continue",
    "sign in to continue",
)
_CHALLENGE_SCAN_LIMIT = 6000
# Statuses that end the chain: the page does not exist, another tier won't help.
_FINAL_STATUSES = (404, 410)
# Tiers that can read a document (PDF, Office): Firecrawl Local, then paid.
DOCUMENT_TIERS = ("local", "firecrawl")

_cache: Optional[FetchCache] = None


def _get_cache() -> FetchCache:
    global _cache
    if _cache is None:
        _cache = FetchCache()
    return _cache


def min_chars() -> int:
    raw = os.getenv("FETCH_MIN_CHARS", "").strip()
    try:
        return max(0, int(raw)) if raw else DEFAULT_MIN_CHARS
    except ValueError:
        return DEFAULT_MIN_CHARS


def vpn_proxy() -> Optional[str]:
    return os.getenv("FETCH_VPN_PROXY", "").strip() or None


def configured_tiers() -> List[str]:
    raw = os.getenv("FETCH_TIERS", "").strip()
    if not raw:
        tiers = list(ALL_TIERS)
    else:
        tiers = [t.strip().lower() for t in raw.split(",") if t.strip()]
    return [t for t in tiers if t in ALL_TIERS and (t != "vpn" or vpn_proxy())]


def free_tiers() -> List[str]:
    """Configured tiers without the paid one, for fetches nobody asked for."""
    return [t for t in configured_tiers() if t != "firecrawl"]


def looks_blocked(text: str, html: str = "") -> bool:
    """True for challenge / bot-wall pages."""
    if len(text) > _CHALLENGE_SCAN_LIMIT:
        return False
    # The head of the HTML holds the <title>; the text holds what a visitor
    # sees. A challenge page can bury its message far into a big HTML file.
    sample = f"{html[:_CHALLENGE_SCAN_LIMIT]}\n{text}".lower()
    return any(marker in sample for marker in _CHALLENGE_MARKERS)


def _verdict(doc: CrawledDocument, html: str = "") -> Optional[str]:
    """None when ``doc`` is acceptable, otherwise why it is not."""
    if doc.status == "failed":
        return doc.error_message or "failed"
    text = doc.markdown or ""
    if looks_blocked(text, html):
        return "challenge page"
    if len(text.strip()) < min_chars():
        return f"thin page ({len(text.strip())} chars)"
    return None


DEFAULT_SHELL_RATIO = 0.01
# Below this much HTML a low ratio is just a small page with some boilerplate.
_SHELL_MIN_HTML = 100_000
# This much text is a real page whatever the ratio: Amazon product pages carry
# 2.5 MB of HTML around 18 KB of perfectly good text.
_SHELL_MAX_TEXT = 4000


def shell_ratio() -> float:
    raw = os.getenv("FETCH_SHELL_RATIO", "").strip()
    try:
        return max(0.0, float(raw)) if raw else DEFAULT_SHELL_RATIO
    except ValueError:
        return DEFAULT_SHELL_RATIO


def script_shell(doc: CrawledDocument, html: str) -> Optional[str]:
    """Why an http page looks like a JavaScript shell, or None if it does not."""
    ratio = shell_ratio()
    if ratio <= 0 or len(html) < _SHELL_MIN_HTML:
        return None
    text = len((doc.markdown or "").strip())
    if text >= _SHELL_MAX_TEXT or text / len(html) >= ratio:
        return None
    return f"script shell ({text} chars of text in {len(html) // 1024} KB of HTML)"


DEFAULT_MIN_COVERAGE = 0.25
# Pages with less visible text than this are too small to judge coverage on.
_COVERAGE_MIN_VISIBLE = 2000


def min_coverage() -> float:
    raw = os.getenv("FETCH_MIN_COVERAGE", "").strip()
    try:
        return max(0.0, float(raw)) if raw else DEFAULT_MIN_COVERAGE
    except ValueError:
        return DEFAULT_MIN_COVERAGE


def _visible_chars(html: str) -> int:
    import lxml.html

    try:
        tree = lxml.html.fromstring(html)
    except Exception:
        return 0
    for node in tree.xpath("//script|//style|//noscript|//template|//svg"):
        node.drop_tree()
    return len(" ".join(tree.text_content().split()))


def partial_extraction(doc: CrawledDocument, html: str) -> Optional[str]:
    """Why the extracted text looks like a fraction of what the page shows.

    Text extraction keeps what it takes for the main article. On store
    category pages, contact pages and news front pages that is an intro
    paragraph or a cookie banner, while the product grid, prices or link
    lists are dropped. Articles come out at 0.9 or more of the visible text,
    Amazon product pages at 0.5; the broken pages were at 0.03-0.10.
    """
    floor = min_coverage()
    if floor <= 0 or not html or doc.metadata.get("product_listing"):
        return None
    visible = _visible_chars(html)
    if visible < _COVERAGE_MIN_VISIBLE:
        return None
    text = len((doc.markdown or "").strip())
    if text / visible >= floor:
        return None
    return f"partial text ({text} of {visible} visible chars)"


_CODE_FENCE = re.compile(r"```.*?```|`[^`\n]*`", re.DOTALL)
_TEMPLATE = re.compile(TEMPLATE_PATTERN)
_MD_PREFIX = re.compile(r"^[\s>#*+\-|]*")
# Loading placeholders that count against a page's text, shared with the
# browser's settle condition. Unrendered templates are counted separately.
_PLACEHOLDER_LINES = [re.compile(p, re.IGNORECASE) for p in PLACEHOLDER_PATTERNS]
# A shell holds at least this many placeholder lines or templates...
_SHELL_MIN_MARKERS = 2
_SHELL_MIN_TEMPLATES = 3
# ...and less real text than this once they are taken out.
_SHELL_MAX_REAL_TEXT = 1500
# A rendered page with this little text in this much HTML has not shown its
# content yet (Royal Mail tracking: 832 chars in 210 KB). Stricter than the
# http check: a rendered DOM carries more markup than the served HTML.
_RENDERED_SHELL_RATIO = 0.005
_RENDERED_SHELL_MIN_HTML = 150_000


def _placeholder_line(line: str) -> bool:
    bare = _MD_PREFIX.sub("", line).strip().replace("\\", "")
    return any(p.search(bare) for p in _PLACEHOLDER_LINES)


def loading_shell(markdown: str) -> Optional[str]:
    """Why ``markdown`` looks like a page whose content has not loaded yet.

    Two signs, both only on pages with little other text: loading
    placeholders ("Loading...", "Checking the tracking number ...", lines of
    dots) and unrendered ``{{ template }}`` expressions. Code blocks are left
    out, so documentation that shows template syntax is not a shell.
    """
    text = _CODE_FENCE.sub(" ", markdown or "")
    templates = len(_TEMPLATE.findall(text.replace("\\", "")))
    text = _TEMPLATE.sub(" ", text.replace("\\", ""))
    lines = [line for line in text.splitlines() if line.strip()]
    markers = [line for line in lines if _placeholder_line(line)]
    real = sum(len(line.strip()) for line in lines if not _placeholder_line(line))
    if real >= _SHELL_MAX_REAL_TEXT:
        return None
    if templates >= _SHELL_MIN_TEMPLATES:
        return f"unrendered templates ({templates} {{{{ }}}} expressions)"
    if len(markers) >= _SHELL_MIN_MARKERS:
        return (
            f"loading placeholders ({len(markers)} lines, {real} chars of other text)"
        )
    return None


def rendered_shell(doc: CrawledDocument, html: str) -> Optional[str]:
    """Why a browser-rendered page looks like it has not loaded its content."""
    reason = loading_shell(doc.markdown or "")
    if reason or doc.metadata.get("product_listing"):
        return reason
    text = len((doc.markdown or "").strip())
    if (
        len(html) >= _RENDERED_SHELL_MIN_HTML
        and text < _SHELL_MAX_REAL_TEXT
        and text / len(html) < _RENDERED_SHELL_RATIO
    ):
        return f"script shell ({text} chars of text in {len(html) // 1024} KB of rendered HTML)"
    return None


# A page body that shows less text than this has not rendered its content.
_EMPTY_BODY_CHARS = 200


def _body_chars(html: str) -> Optional[int]:
    """Visible text in ``<body>``, or None when the HTML has no body."""
    import lxml.html

    try:
        tree = lxml.html.fromstring(html)
    except Exception:
        return None
    bodies = tree.xpath("//body")
    if not bodies:
        return None
    body = bodies[0]
    for node in body.xpath(".//script|.//style|.//noscript|.//template|.//svg"):
        node.drop_tree()
    return len(" ".join(body.text_content().split()))


def metadata_only(doc: CrawledDocument, html: str) -> Optional[str]:
    """Why an http page's text looks like it came only from its metadata.

    A JavaScript app (Thingiverse thing pages, Next.js and React sites) can
    serve an empty app root next to JSON-LD and meta tags. Text extraction
    then builds a page from the description in those tags and passes the
    length check, while everything the app renders is missing.
    """
    if not html:
        return None
    shown = _body_chars(html)
    if shown is None or shown >= _EMPTY_BODY_CHARS:
        return None
    return (
        f"empty app root ({shown} chars shown in <body>, text only from page metadata)"
    )


def amazon_shell(doc: CrawledDocument, html: str) -> Optional[str]:
    """An Amazon product page frame without the product (see amazon.product_shell)."""
    from . import amazon

    if amazon.product_shell(doc.final_url or doc.request_url, html):
        return "Amazon product page without the product (page frame only)"
    return None


def needs_browser(doc: CrawledDocument, html: str) -> Optional[str]:
    """Why an accepted http page should still be rendered, or None."""
    return (
        amazon_shell(doc, html)
        or loading_shell(doc.markdown or "")
        or script_shell(doc, html)
        or metadata_only(doc, html)
        or partial_extraction(doc, html)
    )


_HASH_ROUTE = re.compile(r"#!?/")


def hash_route(url: str) -> bool:
    """True for single-page-app routes such as ``/track#/results/X``.

    The part after ``#`` never reaches the server, so the http tier gets the
    bare app; only a browser renders the route.
    """
    _, _, fragment = url.partition("#")
    return bool(fragment) and _HASH_ROUTE.match("#" + fragment) is not None


def _html_to_markdown(html: str, url: str) -> str:
    import trafilatura

    extracted = trafilatura.extract(
        html,
        url=url,
        output_format="markdown",
        include_links=True,
        include_tables=True,
        include_images=False,
        favor_recall=True,
    )
    return extracted or ""


def _content_type(resp) -> str:
    try:
        return str((resp.headers or {}).get("content-type", "")).lower()
    except Exception:
        return ""


def _raw_text(resp) -> str:
    body = getattr(resp, "body", b"")
    if isinstance(body, (bytes, bytearray)):
        encoding = getattr(resp, "encoding", None) or "utf-8"
        return bytes(body).decode(encoding, errors="replace")
    return str(body or "")


def _passthrough(resp) -> Optional[str]:
    """JSON, XML, RSS and plain text come back as they are, not as escaped Markdown."""
    ctype = _content_type(resp)
    if not any(t in ctype for t in ("json", "xml", "rss", "atom", "text/plain")):
        return None
    text = _raw_text(resp)
    if "json" in ctype:
        import json

        try:
            text = json.dumps(json.loads(text), indent=1, ensure_ascii=False)
        except ValueError:
            pass
    return text


# Content types of documents Firecrawl Local can read (besides PDF).
_OFFICE_TYPES = (
    "officedocument",
    "msword",
    "ms-excel",
    "ms-powerpoint",
    "opendocument",
    "application/rtf",
    "text/rtf",
    "epub",
)
_OFFICE_EXT = re.compile(r"\.(docx?|xlsx?|pptx?|odt|ods|odp|rtf|epub)$", re.IGNORECASE)
# Content types whose bodies are text a page can be read from.
_TEXT_TYPES = ("text/", "html", "xml", "json", "javascript", "rss", "atom")
# Content types that are never text; anything else unknown is sniffed.
_BINARY_TYPES = (
    "image/",
    "audio/",
    "video/",
    "font/",
    "zip",
    "gzip",
    "compress",
    "x-tar",
    "rar",
    "7z",
    "msdownload",
    "executable",
    "wasm",
)
_SNIFF_BYTES = 2048


def _body_head(resp) -> bytes:
    body = getattr(resp, "body", b"")
    if isinstance(body, (bytes, bytearray)):
        return bytes(body[:_SNIFF_BYTES])
    return str(body or "")[:_SNIFF_BYTES].encode("utf-8", errors="replace")


def _looks_textual(head: bytes) -> bool:
    if not head:
        return True
    if b"\x00" in head:
        return False
    decoded = head.decode("utf-8", errors="replace")
    return decoded.count("\ufffd") <= len(decoded) * 0.05


def body_kind(content_type: str, head: bytes, url: str) -> Optional[str]:
    """"pdf" or "office" for a document, "binary" for other non-text, else None.

    Content type first, then the body's magic bytes: a PDF served as
    ``application/octet-stream`` (or with no type at all) is still a PDF.
    """
    from urllib.parse import urlsplit

    ctype = (content_type or "").lower()
    if "pdf" in ctype or head.lstrip()[:5] == b"%PDF-":
        return "pdf"
    if any(t in ctype for t in _OFFICE_TYPES) or head.startswith(b"{\\rtf"):
        return "office"
    path = urlsplit(url).path or ""
    if head.startswith((b"PK\x03\x04", b"\xd0\xcf\x11\xe0")) and _OFFICE_EXT.search(path):
        return "office"
    if any(t in ctype for t in _TEXT_TYPES):
        return None
    if any(t in ctype for t in _BINARY_TYPES):
        return "binary"
    return None if _looks_textual(head) else "binary"


def document_url(url: str) -> Optional[str]:
    """"pdf" or "office" when the URL's path names a document file."""
    from urllib.parse import urlsplit

    try:
        path = urlsplit(url).path or ""
    except ValueError:
        return None
    if path.lower().endswith(".pdf"):
        return "pdf"
    if _OFFICE_EXT.search(path):
        return "office"
    return None


def _not_a_page(url: str, final_url: str, resp, tier: str) -> Optional[CrawledDocument]:
    """A failed result for a document or binary body, or None for a page.

    Decoding a docx (a ZIP) or an image as text gives kilobytes of garbage
    that passes the length check. Documents are marked so the chain can hand
    them to a document reader.
    """
    ctype = _content_type(resp)
    kind = body_kind(ctype, _body_head(resp), final_url)
    if kind is None:
        return None
    meta = {"fetched_via": tier, "status_code": getattr(resp, "status", None), "content_type": ctype}
    if kind == "binary":
        message = f"binary content ({ctype or 'no content type'}), not a page"
    else:
        meta["document"] = kind
        message = f"document ({kind}): needs a document reader"
    return CrawledDocument(
        request_url=url,
        final_url=final_url,
        status="failed",
        markdown="",
        error_message=message,
        metadata=meta,
    )


def _doc_from_scrapling(url: str, resp, tier: str) -> tuple[CrawledDocument, str]:
    status = getattr(resp, "status", None)
    final_url = str(getattr(resp, "url", None) or url)
    if status is None or status < 400:
        odd = _not_a_page(url, final_url, resp, tier)
        if odd is not None:
            return odd, ""
    raw = _passthrough(resp)
    if raw is not None:
        meta = {
            "fetched_via": tier,
            "status_code": status,
            "content_type": _content_type(resp),
        }
        failed = status is not None and status >= 400
        return (
            CrawledDocument(
                request_url=url,
                final_url=final_url,
                status="failed" if failed else "success",
                markdown=raw,
                error_message=f"HTTP {status}" if failed else None,
                metadata=meta,
            ),
            "",
        )
    html = ""
    try:
        html = resp.html_content or ""
    except Exception:
        html = ""
    markdown = _html_to_markdown(html, final_url) if html else ""
    if not markdown:
        # Some Scrapling responses carry ready Markdown; on others `markdown`
        # is a method, which must never end up as the page text.
        try:
            value = getattr(resp, "markdown", None)
        except Exception:
            value = None
        markdown = value if isinstance(value, str) else ""
    meta = {"fetched_via": tier, "status_code": status}
    if status is not None and status >= 400:
        return (
            CrawledDocument(
                request_url=url,
                final_url=final_url,
                status="failed",
                markdown=markdown,
                error_message=f"HTTP {status}",
                metadata=meta,
            ),
            html,
        )
    return (
        CrawledDocument(
            request_url=url,
            final_url=final_url,
            status="success",
            markdown=markdown,
            metadata=meta,
        ),
        html,
    )


async def _tier_http(
    url: str,
    timeout: int,
    proxy: Optional[str] = None,
    cookies: Optional[dict] = None,
) -> tuple[CrawledDocument, str]:
    from scrapling.fetchers import AsyncFetcher

    extra: dict = {"proxy": proxy} if proxy else {}
    if cookies:
        # A site session (Amazon UK): in memory only, never logged.
        extra["cookies"] = cookies
    resp = await AsyncFetcher.get(
        url,
        impersonate="chrome",
        stealthy_headers=True,
        follow_redirects=True,
        timeout=timeout,
        retries=1,
        **extra,
    )
    return _doc_from_scrapling(url, resp, "http")


# Time a browser tier keeps after its settle deadline to scroll, capture the
# HTML and convert it, so the tier timeout does not throw the page away.
_CAPTURE_MARGIN_S = 6


def settle_cap_ms(timeout: float, wait: Optional[PageWait] = None) -> int:
    """How long a browser tier may wait for the page to settle, in ms."""
    wait_ms = wait.wait_ms if wait else 0
    budget = (timeout - _CAPTURE_MARGIN_S) * 1000
    return int(max(1000, min(SETTLE_CAP_MS + wait_ms, budget)))


def browser_timeout(timeout: int, wait: Optional[PageWait] = None) -> int:
    """The browser tier's timeout: room for two loads plus the settle wait."""
    return timeout * 2 + (wait.wait_ms // 1000 if wait else 0)


async def _tier_browser(
    url: str, timeout: int, wait: Optional[PageWait] = None
) -> tuple[CrawledDocument, str]:
    from . import crawl_page_async
    from .config import build_markdown_run_config

    deadline = int(time.time() * 1000) + settle_cap_ms(timeout, wait)
    config = build_markdown_run_config(wait=wait, deadline_epoch_ms=deadline)
    doc = await crawl_page_async(url, config=config, timeout=timeout)
    doc.metadata = {**(doc.metadata or {}), "fetched_via": "browser"}
    status = doc.metadata.get("status_code")
    if isinstance(status, int) and status >= 400:
        # The browser renders error pages too; an HTTP error is not content.
        doc.status = "failed"
        doc.error_message = f"HTTP {status}"
    return doc, getattr(doc, "html", None) or ""


def _settle_action(cap_ms: int, wait: Optional[PageWait]):
    """A Scrapling ``page_action`` that waits for the page to settle.

    Network idle alone returns before pages that fetch their results after a
    timer or a token check; this runs the browser tier's settle condition.
    A page that never settles is captured as it is once ``cap_ms`` is up.
    """
    from .config import build_content_wait_condition

    condition = build_content_wait_condition(wait, cap_ms=cap_ms)[len("js:") :]

    async def settle(page):
        try:
            await page.wait_for_function(condition, polling=100, timeout=cap_ms + 2000)
        except Exception as exc:  # noqa: BLE001 - capture the page as it is
            LOGGER.debug("Settle wait ended early: %s", exc)
        return page

    return settle


async def _tier_stealth(
    url: str,
    timeout: int,
    proxy: Optional[str] = None,
    wait: Optional[PageWait] = None,
) -> tuple[CrawledDocument, str]:
    from scrapling.fetchers import StealthyFetcher

    extra = {"proxy": proxy} if proxy else {}
    with seeded_profile() as profile:
        resp = await StealthyFetcher.async_fetch(
            url,
            headless=True,
            solve_cloudflare=True,
            network_idle=True,
            block_webrtc=True,
            timeout=timeout * 1000,
            page_action=_settle_action(settle_cap_ms(timeout, wait), wait),
            **extra,
            **stealth_profile_kwargs(profile),
        )
    return _doc_from_scrapling(url, resp, "stealth")


async def _tier_vpn(
    url: str, timeout: int, wait: Optional[PageWait] = None
) -> tuple[CrawledDocument, str]:
    """http through the VPN exit, then the stealth browser if that is not enough."""
    proxy = vpn_proxy()
    if not (wait and wait.explicit) and not hash_route(url):
        doc, html = await _tier_http(url, timeout, proxy)
        if _verdict(doc, html) is None and needs_browser(doc, html) is None:
            doc.metadata["fetched_via"] = "vpn-http"
            return doc, html
    extra = {"wait": wait} if wait else {}
    doc, html = await _tier_stealth(url, timeout * 3, proxy, **extra)
    doc.metadata["fetched_via"] = "vpn-stealth"
    return doc, html


def _add_product_facts(doc: CrawledDocument, html: str) -> None:
    """Put rating/price/availability from the markup above the page text."""
    from . import product_facts

    url = doc.final_url or doc.request_url
    try:
        results = product_facts.listing(html, url)
        facts = None if results else product_facts.extract(html, url)
    except Exception as exc:  # never lose a page over its extras
        LOGGER.debug("product facts failed for %s: %s", doc.request_url, exc)
        return
    if results:
        # A store search page: the clean list replaces the tracking-link text.
        doc.markdown = results
        doc.metadata["product_facts"] = True
        doc.metadata["product_listing"] = True
    elif facts:
        doc.markdown = f"{facts}\n{doc.markdown or ''}"
        doc.metadata["product_facts"] = True


_FACTS_HEAD = "## Product facts (from page markup)\n\n"


async def _add_amazon_variants(
    doc: CrawledDocument, html: str, session: Optional[Any] = None
) -> None:
    """On amazon.co.uk product pages: whose prices these are, and every variant's price.

    ``session`` is the :class:`amazon.SessionInfo` the http tier used (its
    cookies go with the price calls too), or None when the page was fetched
    without one.
    """
    from . import amazon

    url = doc.final_url or doc.request_url
    if not amazon.uk_product(url) or not html:
        return
    try:
        tw = amazon.twister(html)
        if tw is None and not (doc.markdown or "").startswith(_FACTS_HEAD):
            # Not a product page (an interstitial, a CAPTCHA): nothing to add.
            return
        login = amazon.page_login(html)
        table = ""
        if tw is not None:
            problems = await amazon.price_variants(
                url, tw, cookies=session.cookies if session else None
            )
            avail = ""
            found = re.search(r"\*\*Availability:\*\* ([^\n]*)", doc.markdown or "")
            if found:
                avail = found.group(1)
            table = amazon.variants_markdown(tw, avail, problems)
            doc.metadata["amazon_variants"] = len(tw.variants)
            if problems:
                doc.metadata["warning"] = "variant prices: " + "; ".join(
                    dict.fromkeys(problems)
                )
        line = amazon.session_line(login, bool(tw and tw.prime), session)
    except Exception as exc:  # never lose a page over its extras
        LOGGER.debug("Amazon variants failed for %s: %s", url, exc)
        return
    doc.metadata["session"] = login or "unknown"
    if session is not None and session.configured and login != amazon.LOGGED_IN:
        # A session is configured but this sheet is logged out: do not keep
        # it, so the next fetch after a fresh login is not served from cache.
        doc.metadata["no_cache"] = True
    text = doc.markdown or ""
    if text.startswith(_FACTS_HEAD):
        end = text.find("\n\n", len(_FACTS_HEAD))
        end = len(text) if end < 0 else end + 1
        facts = _FACTS_HEAD + line + "\n" + text[len(_FACTS_HEAD) : end]
        doc.markdown = facts + ("\n" + table if table else "") + text[end:]
    else:
        head = _FACTS_HEAD + line + "\n"
        doc.markdown = head + ("\n" + table if table else "") + "\n" + text


_CONTACT_PATH = re.compile(
    r"contact|about|support|help|impressum|kontakt|find-us|locations?|stores?|branch",
    re.IGNORECASE,
)
_TEL_HREF = re.compile(r'href=["\']tel:([^"\']+)["\']', re.IGNORECASE)
_MAIL_HREF = re.compile(r'href=["\']mailto:([^"\'?]+)', re.IGNORECASE)


def _add_contact_links(doc: CrawledDocument, html: str) -> None:
    """On contact-type pages, keep phone/e-mail links the text conversion cut.

    Both extractors trim headers and footers, which is where many sites put
    the phone number (telonic.co.uk/contact/ lost its only one).
    """
    from urllib.parse import unquote, urlparse

    if not _CONTACT_PATH.search(urlparse(doc.final_url or doc.request_url).path or ""):
        return
    text = doc.markdown or ""
    digits = re.sub(r"\D", "", text)
    found: list[str] = []
    for raw in dict.fromkeys(_TEL_HREF.findall(html)):
        number = unquote(raw).strip()
        if number and re.sub(r"\D", "", number) not in digits:
            found.append(f"phone {number}")
    for raw in dict.fromkeys(_MAIL_HREF.findall(html)):
        mail = unquote(raw).strip()
        if mail and mail.lower() not in text.lower():
            found.append(f"e-mail {mail}")
    if found:
        doc.markdown = (
            f"{text.rstrip()}\n\nContact links on the page: {'; '.join(found[:6])}\n"
        )


def _incomplete(
    doc: CrawledDocument,
    reason: str,
    attempts: list[str],
    url: str,
    *,
    extra: Optional[dict] = None,
    note: str = "no other tier rendered more",
    missing: str = "Products, prices or listings are probably missing",
) -> CrawledDocument:
    """The partial http text, reported as a failure that still carries it.

    Status is "failed" so a caller cannot mistake it for the page; the text
    stays in ``markdown`` for whatever it is worth. Never cached, so the next
    request tries every tier again.
    """
    message = (
        f"Incomplete page: {reason}; {note}. {missing}; the partial text is attached."
    )
    doc.request_url = url
    doc.status = "failed"
    doc.error_message = message
    doc.metadata = {
        **doc.metadata,
        **(extra or {}),
        "incomplete": True,
        "tiers_tried": attempts,
    }
    doc.metadata.pop("warning", None)
    return doc


_RUNNERS = {
    "http": _tier_http,
    "browser": _tier_browser,
    "stealth": _tier_stealth,
    "vpn": _tier_vpn,
}


# Why an http page looked incomplete, for which Firecrawl Local gets a quick
# try before a browser: its own fetch and HTML cleaner can see what
# trafilatura dropped. Pages that only scripts fill (loading placeholders, an
# empty app root) are left to the browser: a plain fetch cannot help there.
_SECOND_OPINION_ON = ("script shell", "partial text", "Amazon product page")


def second_opinion_wanted(reason: str) -> bool:
    return reason.startswith(_SECOND_OPINION_ON)


async def _second_opinion(
    url: str,
    reason: str,
    http_doc: CrawledDocument,
    http_html: str,
    attempts: list[str],
    amazon_session: Any,
    amazon_pending: dict,
    opinion: dict,
) -> Optional[CrawledDocument]:
    """Firecrawl Local's page when it passes the router's own checks, else None.

    The page gets the same extras as an http page (product facts, Amazon
    variants, contact links), read from the HTML Firecrawl Local fetched.
    Amazon variants come from the http tier's HTML instead when only that
    one carries the variant data, with the session it was fetched with.
    It is accepted only if it is not a challenge, is long enough and is not
    itself a shell or partial page; otherwise the browser tiers go on as
    before. ``opinion`` collects the outcome for the log.
    """
    from . import amazon

    waited = await page_pacing.wait_turn(url)
    result = await firecrawl_local.scrape(
        url, timeout=firecrawl_local.second_timeout(), raw_html=True
    )
    if result is None:  # not running, or refused: the chain goes on as before
        return None
    doc, html = result.doc, result.html
    if doc.status != "failed" and html:
        _add_product_facts(doc, html)
        if amazon_session is not None and not amazon_shell(doc, html):
            used, variants_html = amazon_session, html
            if amazon.twister(html) is None and http_html and amazon.twister(http_html) is not None:
                variants_html = http_html
            elif used.configured:
                used = amazon.SessionInfo(None, True, "the local tier sends no session")
            amazon_pending[id(doc)] = (variants_html, used)
        _add_contact_links(doc, html)
    problem = _verdict(doc, html) or needs_browser(doc, html)
    if problem is None and result.needs_javascript:
        problem = "Firecrawl Local says the page needs JavaScript"
    page_pacing.record(
        url, "local", result.seconds, _outcome(doc, problem), waited=waited, note=problem or ""
    )
    opinion.update(
        outcome="won" if problem is None else ("error" if doc.status == "failed" else "lost"),
        trigger=reason.split(" (")[0],
        seconds=result.seconds,
        http_chars=len(http_doc.markdown or ""),
        local_chars=len(doc.markdown or ""),
        reason=problem,
        ended=time.monotonic(),
    )
    if problem is None:
        LOGGER.info("Firecrawl Local second opinion won for %s in %.1fs", url, result.seconds)
        doc.metadata["second_opinion"] = reason
        return doc
    LOGGER.info("Firecrawl Local second opinion lost for %s: %s", url, problem)
    attempts.append(f"local: second opinion lost: {problem}")
    amazon_pending.pop(id(doc), None)
    return None


async def fetch(
    url: str,
    *,
    approve: Optional[firecrawl_tier.Approver] = None,
    tiers: Optional[Iterable[str]] = None,
    timeout: int = 20,
    fresh: bool = False,
    wait: Optional[PageWait] = None,
    ocr: bool = True,
) -> CrawledDocument:
    """Fetch ``url`` through the tiers until one returns a real page.

    ``wait`` tells the browser tiers what to wait for before capture; with an
    explicit ``wait_for`` or ``wait_ms`` the http tier is skipped, as it is
    for hash routes (``#/...``), which only a browser renders. ``ocr=False``
    tells site routes that read text from images (AliExpress descriptions)
    to skip it; such a page is cached apart from the OCR one.
    """
    opinion: dict = {}
    doc = await _fetch(
        url,
        approve=approve,
        tiers=tiers,
        timeout=timeout,
        fresh=fresh,
        wait=wait,
        ocr=ocr,
        opinion=opinion,
    )
    if opinion:
        # One log line per second opinion; after a loss, also how the rest of
        # the chain went, so a week of use shows what the try saves or costs.
        outcome = opinion.pop("outcome")
        ended = opinion.pop("ended")
        if outcome != "won":
            opinion["after_seconds"] = time.monotonic() - ended
            opinion["final_tier"] = (
                "incomplete"
                if doc.metadata.get("incomplete")
                else doc.metadata.get("fetched_via") if doc.status != "failed" else "none"
            )
        firecrawl_local.record("second_opinion", url, outcome, **opinion)
    return doc


async def _fetch(
    url: str,
    *,
    approve: Optional[firecrawl_tier.Approver],
    tiers: Optional[Iterable[str]],
    timeout: int,
    fresh: bool,
    wait: Optional[PageWait],
    ocr: bool,
    opinion: dict,
) -> CrawledDocument:
    from . import amazon, site_routes

    cache = _get_cache()
    variant = _cache_variant(url, ocr)
    if not fresh:
        cached = cache.get(url, variant)
        if cached is not None:
            cached.metadata["from_cache"] = True
            return cached

    order = [t for t in (tiers or configured_tiers()) if t in ALL_TIERS]
    attempts: list[str] = []
    best: Optional[CrawledDocument] = None

    # A document (PDF, Office file) is read by Firecrawl Local, and by paid
    # Firecrawl only when that cannot. Known from the URL here, or from the
    # http tier's content type and body below.
    document = document_url(url)
    if document:
        order = [t for t in order if t in DOCUMENT_TIERS]
        attempts.append(f"web tiers: skipped, {document} document URL")
    # Text Firecrawl Local got from a document it could not fully read (a
    # scanned PDF), returned if paid Firecrawl does not do better.
    doc_partial: Optional[CrawledDocument] = None
    doc_partial_why = ""

    routed = await _run_route(url, order, timeout, attempts, ocr)
    if routed is not None:
        # A route marks a page it should not keep (a logged-out sheet shown
        # because the configured session could not be used).
        if not routed.metadata.get("no_cache"):
            cache.put(routed, variant)
        return routed

    # Amazon UK product pages: the session the http tier sends, if any.
    amazon_session = amazon.session_for(url)
    # Variant prices cost extra requests: they are added only to the page the
    # chain returns, not to every tier's attempt.
    amazon_pending: dict[int, tuple[str, Any]] = {}

    async def amazon_finish(chosen: CrawledDocument) -> CrawledDocument:
        pending = amazon_pending.pop(id(chosen), None)
        if pending is not None:
            await _add_amazon_variants(chosen, *pending)
        return chosen

    # The tier path keeps a route's cache word only for URLs no route handles.
    tier_variant = variant if site_routes.match(url) is None else ""
    blocked_seen = False
    # Why the http text looked partial (script shell, low coverage), if it did.
    partial: Optional[str] = None
    partial_doc: Optional[CrawledDocument] = None
    # The partial http text is a loading skeleton, worth less than any real text.
    partial_junk = False
    # A browser tier rendered the page, but its content had not loaded by the
    # end of the settle wait (loading placeholders, templates, a bare shell).
    shell: Optional[str] = None
    shell_doc: Optional[CrawledDocument] = None
    for tier in order:
        if document and tier not in DOCUMENT_TIERS:
            continue
        if tier == "http" and (hash_route(url) or (wait and wait.explicit)):
            why = "hash route" if hash_route(url) else "wait_for/wait_ms"
            attempts.append(f"http: skipped, {why} needs a browser")
            continue
        # A short but real page (no challenge, no error) is not worth a stealth
        # browser or paid credits: those tiers exist for bot walls and failures.
        # A partial http page is different: if the browser came back thin too
        # (it can render before the listings arrive), stealth waits for the
        # network to go idle and gets one more try.
        if (
            tier == "stealth"
            and best is not None
            and not blocked_seen
            and not partial
            and not shell
        ):
            attempts.append("stealth: skipped, page is short but not blocked")
            continue
        # Firecrawl Local reads documents and gives second opinions; it is not
        # a general page tier.
        if tier == "local":
            if not document:
                continue
            waited = await page_pacing.wait_turn(url)
            try:
                result = await firecrawl_local.scrape(
                    url, timeout=firecrawl_local.document_timeout()
                )
            except Exception as exc:  # noqa: BLE001 - paid Firecrawl still gets its go
                LOGGER.warning("Firecrawl Local failed for %s: %s", url, exc)
                attempts.append(f"local: {type(exc).__name__}: {exc}"[:300])
                continue
            if result is None:
                attempts.append("local: skipped, Firecrawl Local is not available")
                continue
            problem = firecrawl_local.document_problem(result)
            local_doc = result.doc
            page_pacing.record(
                url, "local", result.seconds, _outcome(local_doc, problem),
                waited=waited, note=problem or "",
            )
            firecrawl_local.record(
                "document",
                url,
                "ok" if problem is None else ("error" if local_doc.status == "failed" else "rejected"),
                document=document,
                seconds=result.seconds,
                engine=result.engine or None,
                chars=len(local_doc.markdown or ""),
                pages=result.pages,
                scanned=result.scanned_pages or None,
                reason=problem,
            )
            if problem is None:
                LOGGER.info("Read %s via Firecrawl Local in %.1fs", url, result.seconds)
                if result.scanned_pages:
                    local_doc.metadata["warning"] = (
                        f"{result.scanned_pages} of {result.pages} PDF pages are scanned "
                        "images; their text is missing"
                    )
                local_doc.metadata["tiers_tried"] = attempts + ["local: ok"]
                local_doc.request_url = url
                cache.put(local_doc, tier_variant)
                return local_doc
            LOGGER.info("Firecrawl Local rejected %s: %s", url, problem)
            attempts.append(f"local: {problem}")
            if local_doc.metadata.get("status_code") in _FINAL_STATUSES:
                local_doc.metadata["tiers_tried"] = attempts
                local_doc.markdown = ""
                return local_doc
            if local_doc.status != "failed" and (local_doc.markdown or "").strip():
                doc_partial, doc_partial_why = local_doc, problem
            continue
        # The VPN exit is for blocks on this IP, not for pages that are just short.
        if tier == "vpn" and not blocked_seen:
            attempts.append("vpn: skipped, no tier was blocked")
            continue
        # The http text already judged partial is not "a free tier returned the
        # page": Firecrawl stays in play (behind the usual spending guard).
        if tier == "firecrawl" and best is not None and best is not partial_doc:
            attempts.append("firecrawl: skipped, a free tier returned the page")
            continue
        # A browser loaded the page, it just did not show its content in time.
        # Credits are for pages no free tier can open, not for waiting longer.
        if tier == "firecrawl" and shell:
            attempts.append("firecrawl: skipped, a free browser loaded the page")
            continue
        # AliExpress pages go out one at a time, a random gap apart (Firecrawl
        # requests leave from Firecrawl's servers, not this IP).
        waited = await page_pacing.wait_turn(url) if tier != "firecrawl" else 0.0
        start = time.monotonic()
        try:
            if tier == "firecrawl":
                doc = await firecrawl_tier.scrape(
                    url, approve, timeout=max(timeout, 60)
                )
                html = ""
            else:
                tier_timeout = _tier_timeout(tier, timeout, wait)
                extra = {"wait": wait} if wait and tier != "http" else {}
                cookies = amazon_session.cookies if amazon_session else None
                if tier == "http" and cookies:
                    extra["cookies"] = cookies
                doc, html = await _RUNNERS[tier](url, tier_timeout, **extra)
        except Exception as exc:
            attempts.append(f"{tier}: {type(exc).__name__}: {exc}"[:300])
            page_pacing.record(
                url,
                tier,
                time.monotonic() - start,
                "error",
                waited=waited,
                note=type(exc).__name__,
            )
            blocked_seen = True
            continue
        if doc.metadata.get("document") and tier != "firecrawl":
            # The server sent a PDF or Office file: browsers cannot read it,
            # a document reader can.
            document = doc.metadata["document"]
            attempts.append(f"{tier}: {doc.error_message}")
            if any(t in order for t in ("browser", "stealth", "vpn")):
                attempts.append("browser tiers: skipped, a document needs a document reader")
            continue
        if html and doc.status != "failed":
            _add_product_facts(doc, html)
            if amazon_session is not None and not amazon_shell(doc, html):
                used = amazon_session
                if tier != "http" and used.configured:
                    used = amazon.SessionInfo(
                        None, True, f"the {tier} tier sends no session"
                    )
                amazon_pending[id(doc)] = (html, used)
            _add_contact_links(doc, html)
        problem = _verdict(doc, html)
        if document and tier == "firecrawl" and doc.status != "failed":
            # Documents have no length minimum: a one-page form is all there is.
            problem = None if (doc.markdown or "").strip() else "no text in the document"
        elapsed = time.monotonic() - start
        if not (tier == "firecrawl" and doc.metadata.get("blocked")):
            # A Firecrawl call the user did not approve never left: no line.
            page_pacing.record(
                url,
                tier,
                elapsed,
                _outcome(doc, problem),
                waited=waited,
                note=problem or "",
            )
        reason = (
            needs_browser(doc, html) if problem is None and tier == "http" else None
        )
        if tier == "http" and problem and problem.startswith("thin page"):
            # A short loading skeleton is a shell too, not a short page.
            reason = loading_shell(doc.markdown or "")
            problem = None if reason else problem
        if reason is not None and any(t in order for t in ("browser", "stealth")):
            attempts.append(f"http: {reason}")
            if "local" in order and second_opinion_wanted(reason):
                # A second opinion first: Firecrawl Local takes a second or
                # two, a browser five to twenty.
                try:
                    second = await _second_opinion(
                        url, reason, doc, html, attempts, amazon_session, amazon_pending, opinion
                    )
                except Exception as exc:  # noqa: BLE001 - the browser tiers still get their go
                    LOGGER.warning("Firecrawl Local second opinion failed for %s: %s", url, exc)
                    attempts.append(f"local: second opinion failed: {type(exc).__name__}")
                    opinion.update(outcome="error", reason=type(exc).__name__, ended=time.monotonic())
                    second = None
                if second is not None:
                    second.metadata["tiers_tried"] = attempts + ["local: ok (second opinion)"]
                    second.request_url = url
                    await amazon_finish(second)
                    if not second.metadata.get("no_cache"):
                        cache.put(second, tier_variant)
                    return second
            # Readable but probably not the real content: let a browser render
            # it, and fall back to this text if the browser does no better.
            LOGGER.info("Tier http got %s for %s, trying a browser", reason, url)
            partial, partial_doc = reason, doc
            partial_junk = loading_shell(doc.markdown or "") is not None
            if best is None or len(doc.markdown) > len(best.markdown):
                best = doc
            continue
        rendered = tier != "http" and tier != "firecrawl" and doc.status != "failed"
        if rendered and (problem is None or problem.startswith("thin page")):
            why = rendered_shell(doc, html) if problem is None else None
            why = why or loading_shell(doc.markdown or "")
            if why is not None:
                # Rendered, but the content had not arrived by the end of the
                # settle wait. Keep it as a fallback; stealth gets a go.
                LOGGER.info("Tier %s got %s for %s", tier, why, url)
                attempts.append(f"{tier}: {why}")
                if shell_doc is None or len(doc.markdown) > len(shell_doc.markdown):
                    shell, shell_doc = why, doc
                continue
        if problem is None:
            LOGGER.info("Fetched %s via %s in %.1fs", url, tier, elapsed)
            doc.metadata["tiers_tried"] = attempts + [f"{tier}: ok"]
            doc.request_url = url
            await amazon_finish(doc)
            if not doc.metadata.get("no_cache"):
                cache.put(doc, tier_variant)
            return doc
        LOGGER.info("Tier %s rejected %s in %.1fs: %s", tier, url, elapsed, problem)
        attempts.append(f"{tier}: {problem}")
        if doc.metadata.get("status_code") in _FINAL_STATUSES:
            # A real "not found" is an answer, not a bot wall: stop here.
            doc.metadata["tiers_tried"] = attempts
            doc.status = "failed"
            doc.markdown = ""
            return doc
        if doc.metadata.get("blocked") and partial_doc is not None:
            # Paid tier declined (or not yet approved): hand back the partial
            # text, marked incomplete, with what the spend question needs.
            return _incomplete(
                await amazon_finish(partial_doc),
                partial or "partial page",
                attempts,
                url,
                extra={
                    k: doc.metadata[k]
                    for k in ("blocked", "approval_reason", "credits_used_this_period")
                    if k in doc.metadata
                },
                note="Firecrawl was not approved",
            )
        if doc.metadata.get("blocked") and doc_partial is not None:
            return _incomplete(
                doc_partial,
                doc_partial_why,
                attempts,
                url,
                extra={
                    k: doc.metadata[k]
                    for k in ("blocked", "approval_reason", "credits_used_this_period")
                    if k in doc.metadata
                },
                note="Firecrawl (paid, with OCR) was not approved",
                missing="Text on scanned pages is missing",
            )
        if doc.metadata.get("blocked"):
            return CrawledDocument(
                request_url=url,
                final_url=url,
                status="failed",
                markdown="",
                error_message=doc.error_message,
                metadata={**doc.metadata, "tiers_tried": attempts},
            )
        if problem == "challenge page" or doc.status == "failed":
            blocked_seen = True
            continue
        if doc.markdown and (
            best is None
            or len(doc.markdown) > len(best.markdown)
            or (best is partial_doc and partial_junk)
        ):
            best = doc

    if best is not None and best is partial_doc and shell_doc is not None:
        # Two shells: return the one with more text.
        if len(shell_doc.markdown) > len(best.markdown):
            best, partial = None, None
    if best is None and doc_partial is not None:
        return _incomplete(
            doc_partial,
            doc_partial_why,
            attempts,
            url,
            note="no other tier read more",
            missing="Text on scanned pages is missing",
        )
    if best is None and shell_doc is not None:
        return _incomplete(
            await amazon_finish(shell_doc),
            shell or "script shell",
            attempts,
            url,
            note="the page did not finish loading its content in any browser tier",
        )
    if best is not None:
        best.metadata["tiers_tried"] = attempts
        best.request_url = url
        await amazon_finish(best)
        if best is partial_doc:
            return _incomplete(best, partial or "partial page", attempts, url)
        # Nothing passed the length check, but a short page beats no page.
        best.metadata["warning"] = "short page: no tier returned more than this"
        if not best.metadata.get("no_cache"):
            cache.put(best, tier_variant)
        return best

    return CrawledDocument(
        request_url=url,
        final_url=url,
        status="failed",
        markdown="",
        error_message="; ".join(attempts) or "no fetch tier configured",
        metadata={"tiers_tried": attempts},
    )


def _outcome(doc: CrawledDocument, problem: Optional[str]) -> str:
    """ok / challenged / error, for the AliExpress fetch log."""
    if problem == "challenge page" or doc.metadata.get("blocked"):
        return "challenged"
    if doc.status == "failed":
        return "error"
    return "ok"


def _cache_variant(url: str, ocr: bool) -> str:
    """The fetch cache variant of ``url``: "no-ocr", a route's own word, both or ""."""
    from . import site_routes

    found = site_routes.match(url)
    if found is None:
        from . import amazon, site_sessions

        # Logged-in and logged-out Amazon sheets never share a cache entry.
        if amazon.uk_product(url) and "amazon" in site_sessions.configured_refs():
            return "session"
        return ""
    route = found[0]
    parts = []
    if not ocr and route.uses_ocr:
        parts.append("no-ocr")
    if route.cache_variant is not None:
        word = route.cache_variant()
        if word:
            parts.append(word)
    return ",".join(parts)


async def _run_route(
    url: str,
    order: List[str],
    timeout: int,
    attempts: list[str],
    ocr: bool = True,
) -> Optional[CrawledDocument]:
    """A site route's page for ``url``, or None to go on with the tiers.

    Routes load pages in the stealth browser, so they run only when the
    stealth tier is in play. A failed route is noted in ``attempts``. A
    failed page the route marks ``final`` (a site's own anti-bot check, which
    the other free tiers would only meet again) is returned as it is.
    """
    from . import site_routes

    found = site_routes.match(url)
    if found is None or "stealth" not in order:
        return None
    route, target = found
    label = f"route {route.name}"
    tier = f"route:{route.name}"
    waited = await page_pacing.wait_turn(target)
    start = time.monotonic()
    try:
        doc = await route.run(target, timeout * 3, ocr)
    except Exception as exc:  # noqa: BLE001 - the tiers still get their go
        attempts.append(f"{label}: {type(exc).__name__}: {exc}"[:300])
        page_pacing.record(
            target,
            tier,
            time.monotonic() - start,
            "error",
            waited=waited,
            note=type(exc).__name__,
        )
        return None
    page_pacing.record(
        target,
        tier,
        time.monotonic() - start,
        _outcome(doc, _verdict(doc)),
        waited=waited,
        note=(doc.error_message or "") if doc.status == "failed" else "",
    )
    if doc.status == "failed" and doc.metadata.get("final"):
        attempts.append(f"{label}: {doc.error_message}")
        doc.request_url = url
        doc.metadata["tiers_tried"] = attempts + [
            "other tiers: skipped, the route was blocked"
        ]
        return doc
    problem = _verdict(doc)
    if problem is not None:
        attempts.append(f"{label}: {problem}")
        return None
    LOGGER.info("Fetched %s via %s in %.1fs", url, label, time.monotonic() - start)
    doc.request_url = url
    doc.metadata["tiers_tried"] = attempts + [f"{label}: ok"]
    return doc


def _tier_timeout(tier: str, timeout: int, wait: Optional[PageWait]) -> int:
    extra = wait.wait_ms // 1000 if wait else 0
    if tier == "browser":
        return browser_timeout(timeout, wait)
    if tier in ("stealth", "vpn"):
        return (timeout * 3 if tier == "stealth" else timeout) + extra
    return timeout


async def fetch_many(
    urls: List[str],
    *,
    approve: Optional[firecrawl_tier.Approver] = None,
    tiers: Optional[Iterable[str]] = None,
    concurrency: int = 3,
    timeout: int = 20,
    fresh: bool = False,
    wait: Optional[PageWait] = None,
    ocr: bool = True,
    on_done: Optional[Callable[[CrawledDocument], Awaitable[None]]] = None,
) -> List[CrawledDocument]:
    """Fetch every URL (``concurrency`` at a time), results in input order.

    ``on_done(doc)`` is awaited as each page finishes, in completion order
    (progress reporting); a failing callback is logged and ignored.
    """
    import asyncio

    semaphore = asyncio.Semaphore(max(1, concurrency))
    tier_list = list(tiers) if tiers is not None else None

    async def one(u: str) -> CrawledDocument:
        async with semaphore:
            extra = {"wait": wait} if wait else {}
            doc = await fetch(
                u,
                approve=approve,
                tiers=tier_list,
                timeout=timeout,
                fresh=fresh,
                **extra,
                **({} if ocr else {"ocr": False}),
            )
        if on_done is not None:
            try:
                await on_done(doc)
            except Exception as exc:  # noqa: BLE001 - progress must not break a fetch
                LOGGER.debug("Fetch progress callback failed: %s", exc)
        return doc

    return list(await asyncio.gather(*(one(u) for u in urls)))
