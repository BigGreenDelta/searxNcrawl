"""Amazon product pages: every variant with its own price.

A product page with variants (colour, size, style, ...) prices only the
selected one in its HTML. Its "twister" script holds the rest of the family:
which ASIN is which option (``dimensionToAsinMap``, ``variationValues``,
``dimensionValuesDisplayData``) and the query string the page uses for its
own swatch price call (``ajaxUrlParams``). The swatches start empty and the
page fills them from ``/gp/product/ajax/twisterDimensionSlotsDefault``, eight
ASINs per call. This module does the same: it reads the twister data from the
fetched HTML, asks that endpoint for the variants' prices in batches of eight,
and writes a variants table.

Only amazon.co.uk product pages get the extra calls, and only when the page
held twister data; at most ``MAX_PRICED`` variants are priced per page. The
calls go out one at a time across the whole process, a random 0.5 to 1.5 s
apart, and their answers are kept in memory for five minutes. The page,
table included, is kept in the fetch cache, so a repeat costs nothing.

Sessions: when ``SITE_SESSIONS`` names an ``amazon`` session, the http tier
sends its cookies with the page request and the price calls, so both show one
shopper's prices. Whose prices the sheet shows is read from the page itself
(the account greeting and the page's ``isPrime`` flag), never from the config
alone: a browser tier carries no session, and its sheet must not claim one.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
import weakref
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import quote, urlparse

LOGGER = logging.getLogger(__name__)

_AMAZON_HOST = re.compile(r"(^|\.)amazon\.[a-z.]+$")
_UK_HOST = re.compile(r"(^|\.)amazon\.co\.uk$")
_PRODUCT_PATH = re.compile(r"/(?:dp|gp/product|gp/aw/d)/([A-Z0-9]{10})")
_ASIN = re.compile(r"^[A-Z0-9]{10}$")

SLOT_PATH = "/gp/product/ajax/twisterDimensionSlotsDefault"
# The page's own script asks for eight ASINs per call.
BATCH = 8
# Variants priced per page; a larger family lists the rest without a price.
MAX_PRICED = 48
GAP_MIN_S, GAP_MAX_S = 0.5, 1.5
SLOT_TIMEOUT_S = 15
SLOT_TTL_S = 300

# Patchable in tests.
_sleep = asyncio.sleep
_uniform = random.uniform
_clock = time.monotonic

# Whose prices a sheet shows.
LOGGED_IN = "logged_in"
LOGGED_OUT = "logged_out"


def product_asin(url: str) -> Optional[str]:
    """The ASIN of an Amazon product page URL, or None."""
    parts = urlparse(url)
    if not _AMAZON_HOST.search(parts.hostname or ""):
        return None
    found = _PRODUCT_PATH.search(parts.path or "")
    return found.group(1) if found else None


def uk_product(url: str) -> bool:
    """True for an amazon.co.uk product page."""
    return bool(
        product_asin(url) and _UK_HOST.search(urlparse(url).hostname or "")
    )


def product_shell(url: str, html: str) -> bool:
    """True when an Amazon product page came back without its product.

    Amazon now and then answers a plain HTTP client with the page frame only:
    the header, footer and an empty ``dp-container``, but no centre column,
    no title and no price. Its text passes every length check.
    """
    if not html or not product_asin(url):
        return False
    return (
        'id="dp-container"' in html
        and 'id="productTitle"' not in html
        and 'id="ppd"' not in html
    )


# --- twister data ---------------------------------------------------------


@dataclass
class Variant:
    asin: str
    # One value per dimension, in the order of ``Twister.labels``.
    values: list[str]
    state: str = ""  # SELECTED / AVAILABLE / UNAVAILABLE where the page says
    price: str = ""
    was: str = ""
    priced: bool = False  # the price call answered for this ASIN


@dataclass
class Twister:
    current: str
    parent: str
    labels: list[str]
    variants: list[Variant]
    ajax_params: str = ""
    prime: bool = False
    extra: dict[str, Any] = field(default_factory=dict)


def _json_after(text: str, key: str) -> Any:
    """The JSON value that follows ``"key" :`` in a script, or None."""
    found = re.search(r'"%s"\s*:\s*' % re.escape(key), text)
    if not found:
        return None
    try:
        value, _ = json.JSONDecoder().raw_decode(text, found.end())
    except ValueError:
        return None
    return value


_JS_STRINGS = re.compile(r'"((?:[^"\\]|\\.)*)"')


def _ajax_params(block: str) -> str:
    """``ajaxUrlParams``: string literals joined with ``+`` in the script."""
    found = re.search(
        r'"ajaxUrlParams"\s*:\s*((?:"(?:[^"\\]|\\.)*"\s*\+?\s*)+)', block
    )
    if not found:
        return ""
    joined = "".join(_JS_STRINGS.findall(found.group(1)))
    # Only a query string: no spaces, quotes or markup.
    return joined if re.fullmatch(r"[&=%\w.\-~,+]*", joined) else ""


def _twister_block(html: str) -> str:
    start = html.find("twister-js-init-dpx-data")
    if start < 0:
        return ""
    end = html.find("return dataToReturn", start)
    return html[start : end if end > 0 else start + 200_000]


def _states(html: str) -> dict[str, str]:
    """ASIN -> swatch state, from the sort-filter data (one-dimension pages)."""
    found = re.search(
        r'data-a-state="\{&quot;key&quot;:&quot;desktop-twister-sort-filter-data&quot;\}">',
        html,
    )
    if not found:
        return {}
    try:
        data, _ = json.JSONDecoder().raw_decode(html, found.end())
    except ValueError:
        return {}
    dims = (data or {}).get("sortedDimValuesForAllDims") or {}
    if not isinstance(dims, dict) or len(dims) != 1:
        return {}
    out = {}
    for item in next(iter(dims.values())) or []:
        if isinstance(item, dict) and item.get("defaultAsin"):
            out[str(item["defaultAsin"])] = str(item.get("dimensionValueState") or "")
    return out


def _combo_key(key: str) -> tuple[int, ...]:
    try:
        return tuple(int(p) for p in key.split("_"))
    except ValueError:
        return (1 << 30,)


def twister(html: str) -> Optional[Twister]:
    """The variant family of a product page, or None without twister data."""
    block = _twister_block(html)
    if not block:
        return None
    dims = _json_after(block, "dimensions")
    values = _json_after(block, "variationValues")
    combos = _json_after(block, "dimensionToAsinMap")
    display = _json_after(block, "dimensionValuesDisplayData")
    labels_map = _json_after(block, "variationDisplayLabels") or {}
    current = _json_after(block, "currentAsin") or ""
    parent = _json_after(block, "parentAsin") or ""
    if not isinstance(dims, list) or not dims:
        return None
    labels = [
        str(labels_map.get(d) or d.replace("_name", "").replace("_", " ").title())
        if isinstance(labels_map, dict)
        else str(d)
        for d in dims
    ]
    variants: list[Variant] = []
    seen: set[str] = set()
    if isinstance(combos, dict) and isinstance(values, dict):
        for key in sorted(combos, key=_combo_key):
            asin = str(combos[key])
            idx = _combo_key(key)
            if asin in seen or not _ASIN.match(asin) or len(idx) != len(dims):
                continue
            try:
                names = [str(values[d][i]) for d, i in zip(dims, idx)]
            except (KeyError, IndexError, TypeError):
                continue
            seen.add(asin)
            variants.append(Variant(asin, names))
    if isinstance(display, dict):
        # Fallback, and any ASIN the combination map missed.
        for asin, names in display.items():
            if asin in seen or not _ASIN.match(str(asin)) or not isinstance(names, list):
                continue
            seen.add(asin)
            variants.append(Variant(str(asin), [str(n) for n in names]))
    if len(variants) < 2:
        return None
    states = _states(html)
    for v in variants:
        v.state = states.get(v.asin, "")
        if v.asin == current:
            v.state = "SELECTED"
    params = _ajax_params(block)
    return Twister(
        current=str(current),
        parent=str(parent),
        labels=labels,
        variants=variants,
        ajax_params=params,
        prime=bool(re.search(r"[&?]isPrime=1(&|$)", params)),
    )


# --- the price call -------------------------------------------------------


def slot_url(page_url: str, asins: list[str], landing: str, params: str) -> str:
    """The page's own swatch price call for up to eight ASINs."""
    parts = urlparse(page_url)
    origin = f"{parts.scheme or 'https'}://{parts.hostname}"
    asin_list = ",".join(quote(a) for a in asins)
    return (
        f"{origin}{SLOT_PATH}?isDimensionSlotsAjax=1&asinList={asin_list}"
        f"&vs=1&asin={quote(landing)}{params}&deviceType=web"
    )


def _slot_price(div: str) -> tuple[str, str]:
    """(price to pay, struck-out price) from one slot's HTML."""
    if not div:
        return "", ""
    try:
        import lxml.html

        tree = lxml.html.fromstring(div)
    except Exception:  # noqa: BLE001 - a bad slot is just unpriced
        return "", ""

    def first(xp: str) -> str:
        for node in tree.xpath(xp):
            text = " ".join(node.text_content().split())
            if text:
                return text
        return ""

    price = first(
        '//*[contains(@class,"apex-pricetopay-value")]/span[@aria-hidden="true"]'
    ) or first(
        '//*[contains(@class,"apex-pricetopay-value")]/span[contains(@class,"a-offscreen")]'
    )
    was = first(
        '//*[contains(@class,"apex-basisprice-value")]/span[@aria-hidden="true"]'
    ) or first(
        '//*[contains(@class,"apex-basisprice-value")]/span[contains(@class,"a-offscreen")]'
    )
    return price, (was if was and was != price else "")


def parse_slots(text: str) -> dict[str, tuple[str, str]]:
    """ASIN -> (price, was) from a slot answer (JSON parts split by ``&&&``)."""
    out: dict[str, tuple[str, str]] = {}
    for part in (text or "").split("&&&"):
        part = part.strip()
        if not part:
            continue
        try:
            data = json.loads(part)
        except ValueError:
            continue
        if not isinstance(data, dict) or not data.get("ASIN"):
            continue
        content = ((data.get("Value") or {}).get("content")) or {}
        if not isinstance(content, dict):
            continue
        price, was = _slot_price(str(content.get("twisterSlotDiv") or ""))
        if not price:
            raw = (content.get("twisterSlotJson") or {}).get("price")
            price = f"{raw:.2f}" if isinstance(raw, (int, float)) else ""
        out[str(data["ASIN"])] = (price, was)
    return out


class _Turns:
    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.last: Optional[float] = None


# One queue per event loop: an asyncio.Lock belongs to the loop it runs on.
_turns: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _Turns]" = (
    weakref.WeakKeyDictionary()
)


async def _wait_turn() -> None:
    """Let price calls out one at a time, a random gap apart, process-wide."""
    loop = asyncio.get_running_loop()
    turns = _turns.get(loop)
    if turns is None:
        turns = _turns[loop] = _Turns()
    async with turns.lock:
        if turns.last is not None:
            delay = turns.last + _uniform(GAP_MIN_S, GAP_MAX_S) - _clock()
            if delay > 0:
                await _sleep(delay)
        turns.last = _clock()


# (ASIN, with a session) -> (time, price, was). In memory only.
_answers: dict[tuple[str, bool], tuple[float, str, str]] = {}


# (url, cookies) -> (HTTP status, body text)
SlotFetcher = Callable[[str, Optional[dict]], Awaitable[tuple[Optional[int], str]]]


async def _http_get(url: str, cookies: Optional[dict]) -> tuple[Optional[int], str]:
    from scrapling.fetchers import AsyncFetcher

    extra = {"cookies": cookies} if cookies else {}
    resp = await AsyncFetcher.get(
        url,
        impersonate="chrome",
        stealthy_headers=True,
        follow_redirects=True,
        timeout=SLOT_TIMEOUT_S,
        retries=1,
        **extra,
    )
    body = getattr(resp, "body", b"")
    text = body.decode("utf-8", "replace") if isinstance(body, bytes) else str(body)
    return getattr(resp, "status", None), text


async def price_variants(
    page_url: str,
    tw: Twister,
    *,
    cookies: Optional[dict] = None,
    fetcher: Optional[SlotFetcher] = None,
) -> list[str]:
    """Fill in ``price``/``was`` of the variants; returns problems seen."""
    fetcher = fetcher or _http_get
    # The selected variant too, so every row has a price from one source.
    wanted = sorted(tw.variants, key=lambda v: v.asin != tw.current)[:MAX_PRICED]
    by_asin = {v.asin: v for v in tw.variants}
    problems: list[str] = []
    landing = tw.current or (wanted[0].asin if wanted else "")
    now = _clock()
    todo = []
    for v in wanted:
        kept = _answers.get((v.asin, bool(cookies)))
        if kept and now - kept[0] < SLOT_TTL_S:
            v.price, v.was, v.priced = kept[1], kept[2], True
        else:
            todo.append(v)
    for start in range(0, len(todo), BATCH):
        await _wait_turn()
        batch = [v.asin for v in todo[start : start + BATCH]]
        url = slot_url(page_url, batch, landing, tw.ajax_params)
        try:
            status, text = await fetcher(url, cookies)
        except Exception as exc:  # noqa: BLE001 - the table stands without prices
            problems.append(f"price call failed ({type(exc).__name__})")
            continue
        if status != 200:
            problems.append(f"price call answered HTTP {status}")
            continue
        for asin, (price, was) in parse_slots(text).items():
            v = by_asin.get(asin)
            if v is not None:
                v.price, v.was, v.priced = price, was, True
                if price:
                    _answers[(asin, bool(cookies))] = (_clock(), price, was)
        for asin in batch:
            by_asin[asin].priced = True  # asked and answered, priced or not
    return problems


# --- sessions -------------------------------------------------------------


@dataclass
class SessionInfo:
    cookies: Optional[dict]
    configured: bool
    why: str = ""

    def __repr__(self) -> str:  # never print the cookies
        return (
            f"SessionInfo(cookies={len(self.cookies or {})}, "
            f"configured={self.configured}, why={self.why!r})"
        )


def session_for(url: str) -> Optional[SessionInfo]:
    """The Amazon session to send with ``url``, or None for other pages.

    Only amazon.co.uk product pages use one. The cookies stay in memory.
    """
    if not uk_product(url):
        return None
    from . import site_sessions

    if "amazon" not in site_sessions.configured_refs():
        return SessionInfo(None, False, "no Amazon session on this server")
    try:
        session, why = site_sessions.get("amazon")
    except Exception as exc:  # noqa: BLE001 - logged-out sheet still works
        return SessionInfo(None, True, f"session could not be read ({type(exc).__name__})")
    if session is None:
        return SessionInfo(None, True, why or "session could not be read")
    spec = site_sessions.SITES["amazon"]
    cookies = {
        str(c["name"]): str(c["value"])
        for c in session.cookies
        if site_sessions._on_domain(c, spec.login_domain)
    }
    if not cookies:
        return SessionInfo(None, True, "the saved session has no amazon.co.uk cookies")
    # The login cookie names are not confirmed yet, so the cookies go out
    # either way and the page's own greeting decides; without one, the reason
    # is ready for a logged-out sheet.
    why = (
        ""
        if site_sessions.has_login_cookie(session.cookies, spec)
        else "the saved Amazon login has expired or was not captured"
    )
    return SessionInfo(cookies, True, why)


def page_login(html: str) -> Optional[str]:
    """LOGGED_IN / LOGGED_OUT from the page's account greeting, or None."""
    found = re.search(
        r'id="nav-link-accountList-nav-line-1"[^>]*>\s*([^<]*)<', html or ""
    )
    if not found:
        return None
    text = " ".join(found.group(1).split()).lower()
    return LOGGED_OUT if "sign in" in text else LOGGED_IN


def session_line(login: Optional[str], prime: bool, info: Optional[SessionInfo]) -> str:
    """The sheet's first line: whose prices and delivery dates these are."""
    if login == LOGGED_IN:
        who = "your own, logged in with your Amazon session" + (
            " (Prime)" if prime else ""
        )
        return f"- **Prices and delivery:** {who}."
    why = ""
    if info is not None and info.configured:
        why = f" ({info.why or 'the Amazon session was not accepted'})"
    elif info is not None:
        why = f" ({info.why})"
    return (
        f"- **Prices and delivery:** logged out{why}: prices a logged-out "
        "shopper sees; delivery dates are a logged-out shopper's, not Prime dates."
    )


# --- Markdown -------------------------------------------------------------


def _cell(text: str) -> str:
    return (text or "").replace("|", "/").strip()


def variants_markdown(tw: Twister, page_availability: str = "", problems: Optional[list[str]] = None) -> str:
    """The variants table for a product page."""
    heads = [*tw.labels, "ASIN", "Price", "Availability"]
    rows = [
        "| " + " | ".join(heads) + " |",
        "|" + "---|" * len(heads),
    ]
    unpriced = 0
    for v in tw.variants:
        names = list(v.values)
        if v.asin == tw.current and names:
            names[-1] = f"{names[-1]} (this page)"
        if v.price:
            price = v.price + (f" (was {v.was})" if v.was else "")
        elif v.priced:
            price = "no price shown"
        else:
            price = "not loaded"
            unpriced += 1
        if v.asin == tw.current:
            avail = page_availability or "selected"
        elif v.state == "UNAVAILABLE" or (v.priced and not v.price):
            avail = "no featured offer"
        elif v.price or v.state == "AVAILABLE":
            avail = "available"
        else:
            avail = ""
        rows.append(
            "| " + " | ".join(_cell(x) for x in [*names, v.asin, price, avail]) + " |"
        )
    notes = []
    if unpriced:
        cut = len(tw.variants) > MAX_PRICED
        notes.append(
            f"{unpriced} variant(s) not priced"
            + (f": only the first {MAX_PRICED} are asked for" if cut else "")
            + "."
        )
    for problem in dict.fromkeys(problems or []):
        notes.append(f"Variant prices: {problem}.")
    head = f"## Variants ({len(tw.variants)}, prices from the page's own swatch data)\n\n"
    tail = ("\n\n" + "\n".join(f"- {n}" for n in notes)) if notes else ""
    return head + "\n".join(rows) + tail + "\n"
