"""Firecrawl Local as a free tier: documents, and a second opinion on partial pages.

Firecrawl Local (``firecrawl-local serve``, the self-hosted engine from
github.com/firecrawl/firecrawl ``apps/local``) runs on this machine and serves
the Firecrawl v2 API on a loopback port. The router uses it in two places:

- Documents (PDF and Office files) go to it before the paid Firecrawl tier.
  It parses PDFs and docx/xlsx/pptx/odt/rtf/epub locally, with no OCR.
- When the http tier's text looks like a script shell or a partial page, it
  gets one quick try before a browser is launched (see ``fetch_chain``).

It must never reach Firecrawl cloud. Firecrawl Local hands blocked pages,
searches and other routes to Firecrawl cloud unless ``FIRECRAWL_CLOUD=off``,
and with a ``FIRECRAWL_API_KEY`` in its environment that spends credits
outside the router's spending guard. So:

- The base URL must be a literal loopback address; anything else turns the
  tier off.
- Only ``POST /v2/scrape`` is called, never with an ``Authorization`` header
  (Firecrawl Local would pass a caller's bearer on to the cloud as its key),
  and with proxy variables from the environment ignored.
- Before first use, and each time the service comes back after being down,
  the router checks that the cloud hand-off is off: ``OPTIONS /v2/search``
  must answer ``501 CLOUD_ONLY``. Firecrawl Local gives that answer itself,
  without contacting the cloud, only when ``FIRECRAWL_CLOUD`` is off; in any
  other mode the same request is refused with a 403. Anything else leaves the
  tier off and logs an error.
- A result marked ``blocked`` counts as a failure.
- With ``FIRECRAWL_LOCAL_BIN`` set, the MCP server starts the service itself
  (``serve --browser never``) with an environment built from an allowlist:
  no ``FIRECRAWL_API_KEY``, no saved login, ``FIRECRAWL_CLOUD=off``.

When the service is not running the tier is skipped and the chain goes on as
if it were not configured. "Down" is remembered for ``_DOWN_TTL_S`` seconds,
so pages do not each pay for a refused connection.

Every document read and every second opinion is one JSON line in a rotating
log; ``summary()`` (MCP tool ``firecrawl_local_log``) counts the last N days.

Environment:
    FIRECRAWL_LOCAL_URL: base URL of the service (default
        http://127.0.0.1:3002; loopback only; "off" turns the tier off)
    FIRECRAWL_LOCAL_BIN: path of the firecrawl-local binary; when set, the
        MCP server starts ``serve --browser never`` on the URL's port
    FIRECRAWL_LOCAL_HOME: state folder for a service the server starts
        (default ~/.cache/searxncrawl/firecrawl-local)
    FIRECRAWL_LOCAL_TIMEOUT: seconds for a document (default 60)
    FIRECRAWL_LOCAL_SECOND_TIMEOUT: seconds for a second opinion (default 10)
    FIRECRAWL_LOCAL_LOG_PATH: the outcome log (default
        ~/.cache/searxncrawl/firecrawl-local.jsonl; "off" turns it off)
"""

from __future__ import annotations

import asyncio
import atexit
import ipaddress
import json
import logging
import os
import re
import subprocess
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import urlsplit

import httpx

from .document import CrawledDocument

LOGGER = logging.getLogger(__name__)

DEFAULT_URL = "http://127.0.0.1:3002"
DEFAULT_TIMEOUT_S = 60
DEFAULT_SECOND_TIMEOUT_S = 10
DEFAULT_LOG_PATH = Path.home() / ".cache" / "searxncrawl" / "firecrawl-local.jsonl"
DEFAULT_HOME = Path.home() / ".cache" / "searxncrawl" / "firecrawl-local"
LOG_MAX_BYTES = 1024 * 1024
LOG_BACKUPS = 5

# Engines Firecrawl Local names in metadata.engine for parsed documents.
DOCUMENT_ENGINES = ("local-pdf", "local-document")
# A PDF with less text than this per page is mostly images (a scan).
MIN_PDF_CHARS_PER_PAGE = 100
# Seconds a failed probe is trusted before the next one.
_DOWN_TTL_S = 30.0
# Seconds a passed probe is trusted: a service restarted with the cloud
# hand-off on is caught within this time even if no request failed.
_UP_TTL_S = 60.0
_PROBE_TIMEOUT_S = 3.0
_START_WAIT_S = 15.0

_SCANNED = re.compile(r"(\d+) page\(s\) of this PDF are scanned images")
# Firecrawl Local's own word that a page needs JavaScript it did not run.
_JS_WARNING = "builds its content with javascript"


# --- configuration ----------------------------------------------------------


def _env_seconds(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    try:
        return max(1.0, float(raw)) if raw else default
    except ValueError:
        return default


def document_timeout() -> float:
    return _env_seconds("FIRECRAWL_LOCAL_TIMEOUT", DEFAULT_TIMEOUT_S)


def second_timeout() -> float:
    return _env_seconds("FIRECRAWL_LOCAL_SECOND_TIMEOUT", DEFAULT_SECOND_TIMEOUT_S)


def loopback_host(host: str) -> bool:
    """True for a literal loopback address or ``localhost``."""
    host = (host or "").strip("[]").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def base_url() -> Optional[str]:
    """The service's base URL, or None when the tier is off or misconfigured."""
    raw = os.getenv("FIRECRAWL_LOCAL_URL", "").strip()
    if raw.lower() == "off":
        return None
    raw = (raw or DEFAULT_URL).rstrip("/")
    parts = urlsplit(raw)
    if parts.scheme != "http" or not loopback_host(parts.hostname or ""):
        _warn_once(
            "url",
            "FIRECRAWL_LOCAL_URL=%r is not a plain http loopback address; the "
            "Firecrawl Local tier stays off",
            raw,
        )
        return None
    return raw


_warned: set[str] = set()


def _warn_once(key: str, message: str, *args: Any) -> None:
    if key not in _warned:
        _warned.add(key)
        LOGGER.warning(message, *args)


# --- availability -------------------------------------------------------------


@dataclass
class _State:
    status: str = "unknown"  # unknown / up / down / refused
    checked: float = 0.0
    reason: str = ""


_state = _State()
_probe_lock: Optional[asyncio.Lock] = None
_clock = time.monotonic


def reset() -> None:
    """Forget what is known about the service (tests, config changes)."""
    global _state, _probe_lock
    _state = _State()
    _probe_lock = None
    _warned.clear()


def _client(timeout: float) -> httpx.AsyncClient:
    # trust_env=False: HTTP(S)_PROXY must not route loopback calls elsewhere.
    return httpx.AsyncClient(timeout=timeout, trust_env=False, follow_redirects=False)


def _sync_client(timeout: float) -> httpx.Client:
    return httpx.Client(timeout=timeout, trust_env=False, follow_redirects=False)


def judge_probe(health: Optional[httpx.Response], options: Optional[httpx.Response]) -> tuple[str, str]:
    """("up" | "down" | "refused", why) from the two probe answers."""
    if health is None:
        return "down", "not running"
    try:
        engine = (health.json() or {}).get("engine")
    except ValueError:
        engine = None
    if health.status_code != 200 or engine != "firecrawl-local":
        return "refused", f"{health.status_code} from /health is not Firecrawl Local"
    if options is None:
        return "down", "no answer to the cloud check"
    try:
        code = (options.json() or {}).get("code")
    except ValueError:
        code = None
    if options.status_code == 501 and code == "CLOUD_ONLY":
        return "up", "cloud hand-off off"
    return (
        "refused",
        "its Firecrawl cloud hand-off is on (start it with FIRECRAWL_CLOUD=off "
        f"and no FIRECRAWL_API_KEY); cloud check answered {options.status_code} {code}",
    )


async def _probe(base: str) -> tuple[str, str]:
    async with _client(_PROBE_TIMEOUT_S) as client:
        try:
            health = await client.get(f"{base}/health")
        except httpx.HTTPError:
            return judge_probe(None, None)
        try:
            options = await client.request("OPTIONS", f"{base}/v2/search")
        except httpx.HTTPError:
            options = None
        return judge_probe(health, options)


async def ready() -> Optional[str]:
    """None when the service may be used, otherwise why not."""
    global _probe_lock
    base = base_url()
    if base is None:
        return "off"
    cached = _cached_answer()
    if cached is not False:
        return cached
    if _probe_lock is None:
        _probe_lock = asyncio.Lock()
    async with _probe_lock:
        cached = _cached_answer()
        if cached is not False:
            return cached
        status, why = await _probe(base)
        _set_state(status, why, base)
    return None if status == "up" else why


def _cached_answer():
    """What ``ready`` may answer without probing: None, a reason, or False."""
    age = _clock() - _state.checked
    if _state.status == "up" and age < _UP_TTL_S:
        return None
    if _state.status in ("down", "refused") and age < _DOWN_TTL_S:
        return _state.reason
    return False


def _set_state(status: str, why: str, base: str, quiet: bool = False) -> None:
    previous = _state.status
    _state.status, _state.reason, _state.checked = status, why, _clock()
    if status == previous or quiet:
        return
    if status == "up":
        LOGGER.info("Firecrawl Local tier on at %s (cloud hand-off off)", base)
    elif status == "refused":
        LOGGER.error("Firecrawl Local at %s refused: %s", base, why)
    elif previous == "up":
        LOGGER.info("Firecrawl Local at %s went away; tier skipped", base)


def mark_down(why: str) -> None:
    base = base_url() or ""
    _set_state("down", why, base)


# --- scraping -------------------------------------------------------------------


@dataclass
class LocalResult:
    """One answer from Firecrawl Local."""

    doc: CrawledDocument
    html: str = ""
    engine: str = ""
    warning: str = ""
    pages: Optional[int] = None
    seconds: float = 0.0
    extra: dict = field(default_factory=dict)

    @property
    def scanned_pages(self) -> int:
        found = _SCANNED.search(self.warning or "")
        return int(found.group(1)) if found else 0

    @property
    def needs_javascript(self) -> bool:
        return _JS_WARNING in (self.warning or "").lower()


def _failed(url: str, message: str, **meta: Any) -> CrawledDocument:
    return CrawledDocument(
        request_url=url,
        final_url=url,
        status="failed",
        markdown="",
        error_message=message,
        metadata={"fetched_via": "local", **meta},
    )


async def scrape(url: str, *, timeout: float, raw_html: bool = False) -> Optional[LocalResult]:
    """Scrape ``url`` through Firecrawl Local, or None when it is not available."""
    if await ready() is not None:
        return None
    base = base_url()
    if base is None:
        return None
    formats = ["markdown", "rawHtml"] if raw_html else ["markdown"]
    start = _clock()
    try:
        async with _client(timeout + 5) as client:
            resp = await client.post(
                f"{base}/v2/scrape",
                json={"url": url, "formats": formats, "timeout": int(timeout * 1000)},
            )
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        mark_down(f"not running ({type(exc).__name__})")
        return None
    except httpx.HTTPError as exc:
        return LocalResult(
            _failed(url, f"Firecrawl Local request failed: {type(exc).__name__}: {exc}"),
            seconds=_clock() - start,
        )
    seconds = _clock() - start
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    if resp.status_code != 200 or not body.get("success"):
        error = body.get("error") or body.get("code") or resp.text[:200]
        return LocalResult(
            _failed(url, f"Firecrawl Local HTTP {resp.status_code}: {error}"),
            seconds=seconds,
        )
    data = body.get("data")
    data = data if isinstance(data, dict) else {}
    meta = data.get("metadata")
    meta = meta if isinstance(meta, dict) else {}
    engine = str(meta.get("engine") or "")
    warning = str(data.get("warning") or "")
    status = meta.get("statusCode")
    pages = meta.get("numPages")
    doc_meta = {
        "fetched_via": "local",
        "local_engine": engine,
        "title": meta.get("title"),
        "status_code": status,
        "content_type": meta.get("contentType"),
    }
    if isinstance(pages, int):
        doc_meta["pages"] = pages
    markdown = data.get("markdown")
    markdown = markdown if isinstance(markdown, str) else ""
    final_url = meta.get("url") or meta.get("sourceURL") or url
    if data.get("blocked"):
        doc = _failed(url, "Firecrawl Local: blocked", **doc_meta)
    elif isinstance(status, int) and status >= 400:
        doc = _failed(url, f"HTTP {status}", **doc_meta)
        doc.markdown = markdown
    else:
        doc = CrawledDocument(
            request_url=url,
            final_url=final_url,
            status="success",
            markdown=markdown,
            metadata=doc_meta,
        )
    return LocalResult(
        doc,
        html=data.get("rawHtml") if isinstance(data.get("rawHtml"), str) else "",
        engine=engine,
        warning=warning,
        pages=pages if isinstance(pages, int) else None,
        seconds=seconds,
    )


def _visible(text: str) -> int:
    return sum(1 for c in text if not c.isspace())


def document_problem(result: LocalResult) -> Optional[str]:
    """None when ``result`` is a readable document, otherwise why not.

    Documents have their own rule instead of the page length minimum: a
    one-page form is still the whole document. A PDF whose pages are mostly
    scanned images (Firecrawl Local has no OCR) is not readable here.
    """
    doc = result.doc
    if doc.status == "failed":
        return doc.error_message or "failed"
    if result.engine not in DOCUMENT_ENGINES:
        return f"not a document (engine {result.engine or 'unknown'})"
    chars = _visible(doc.markdown or "")
    scanned = result.scanned_pages
    if result.engine == "local-pdf" and result.pages and scanned * 2 >= result.pages:
        return f"scanned PDF ({scanned} of {result.pages} pages are images, no OCR here)"
    if chars == 0:
        return "no text in the document"
    if result.engine == "local-pdf" and result.pages:
        if chars < MIN_PDF_CHARS_PER_PAGE * result.pages:
            return f"little text ({chars} chars over {result.pages} pages), probably scanned"
    return None


# --- outcome log ------------------------------------------------------------------


_log = logging.getLogger("searxncrawl.firecrawl_local")
_log.propagate = False
_log.setLevel(logging.INFO)
_log_path: Optional[Path] = None


def log_path() -> Optional[Path]:
    raw = os.getenv("FIRECRAWL_LOCAL_LOG_PATH", "").strip()
    if raw.lower() == "off":
        return None
    return Path(raw).expanduser() if raw else DEFAULT_LOG_PATH


def _writer() -> Optional[logging.Logger]:
    global _log_path
    path = log_path()
    if path is None:
        return None
    if path != _log_path:
        for handler in list(_log.handlers):
            _log.removeHandler(handler)
            handler.close()
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            path, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS, encoding="utf-8", delay=True
        )
        handler.setFormatter(logging.Formatter("%(message)s"))
        _log.addHandler(handler)
        _log_path = path
    return _log


def host_of(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def record(kind: str, url: str, outcome: str, **fields: Any) -> None:
    """One JSON line: a document read or a second opinion. Never raises."""
    entry = {
        "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "kind": kind,
        "host": host_of(url),
        "outcome": outcome,
    }
    for key, value in fields.items():
        if value is None:
            continue
        entry[key] = round(value, 2) if isinstance(value, float) else value
    try:
        writer = _writer()
        if writer is not None:
            writer.info(json.dumps(entry, ensure_ascii=False))
    except Exception as exc:  # noqa: BLE001 - a log problem must not fail a fetch
        LOGGER.debug("Firecrawl Local log failed: %s", exc)


def read_entries(path: Optional[Path] = None) -> list[dict]:
    path = path or log_path()
    if path is None:
        return []
    files = [path.with_name(f"{path.name}.{n}") for n in range(LOG_BACKUPS, 0, -1)] + [path]
    entries = []
    for file in files:
        if not file.exists():
            continue
        try:
            lines = file.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict) and "time" in entry:
                entries.append(entry)
    return entries


def _avg(values: list[float]) -> str:
    return f"{sum(values) / len(values):.1f} s" if values else "-"


def summary(
    days: int = 7,
    entries: Optional[Iterable[dict]] = None,
    now: Optional[datetime] = None,
) -> str:
    """Markdown: Firecrawl Local documents and second opinions, last ``days`` days."""
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    picked = []
    for entry in read_entries() if entries is None else entries:
        try:
            at = datetime.fromisoformat(entry["time"])
        except (KeyError, TypeError, ValueError):
            continue
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        if at >= since:
            picked.append(entry)
    head = f"# Firecrawl Local tier, last {days} days (UTC)"
    if not picked:
        return f"{head}\n\nNothing logged since {since:%Y-%m-%d %H:%M}.\n"
    docs = [e for e in picked if e.get("kind") == "document"]
    second = [e for e in picked if e.get("kind") == "second_opinion"]
    lines = [head, ""]

    lines += ["## Documents", ""]
    if docs:
        outcomes = Counter(e.get("outcome", "?") for e in docs)
        lines.append(
            f"- Reads: {len(docs)} (ok {outcomes['ok']}, rejected {outcomes['rejected']}, "
            f"error {outcomes['error']})"
        )
        lines.append(f"- Local time: average {_avg([float(e.get('seconds') or 0) for e in docs])}")
        reasons = Counter(e.get("reason") for e in docs if e.get("outcome") != "ok" and e.get("reason"))
        for reason, count in reasons.most_common(5):
            lines.append(f"- {count} x {reason}")
    else:
        lines.append("- None")
    lines.append("")

    lines += ["## Second opinions (http text was a shell or partial)", ""]
    if not second:
        lines.append("- None")
        return "\n".join(lines).rstrip() + "\n"
    outcomes = Counter(e.get("outcome", "?") for e in second)
    won = [e for e in second if e.get("outcome") == "won"]
    lost = [e for e in second if e.get("outcome") == "lost"]
    total = len(second)
    lines += [
        f"- Tries: {total} (won {outcomes['won']}, lost {outcomes['lost']}, "
        f"error {outcomes['error']}); won {100 * len(won) / total:.0f}%",
        f"- Local time: won average {_avg([float(e.get('seconds') or 0) for e in won])}, "
        f"lost average {_avg([float(e.get('seconds') or 0) for e in lost])}",
        "- After a loss, the rest of the chain took "
        f"{_avg([float(e.get('after_seconds') or 0) for e in lost if 'after_seconds' in e])} "
        "on average",
    ]
    finals = Counter(e.get("final_tier") or "none" for e in lost if "final_tier" in e)
    if finals:
        lines.append(
            "- After a loss the page came from: "
            + ", ".join(f"{tier} {n}" for tier, n in finals.most_common())
        )
    reasons = Counter(e.get("reason") for e in lost if e.get("reason"))
    for reason, count in reasons.most_common(5):
        lines.append(f"- Lost {count} x: {reason}")
    lines += [
        "",
        "## By host",
        "",
        "| Host | Tries | Won | Lost | Error | Local avg |",
        "|---|---|---|---|---|---|",
    ]
    by_host: dict[str, list[dict]] = defaultdict(list)
    for e in second:
        by_host[e.get("host") or "?"].append(e)
    for host in sorted(by_host, key=lambda h: (-len(by_host[h]), h)):
        rows = by_host[host]
        c = Counter(e.get("outcome") for e in rows)
        lines.append(
            f"| {host} | {len(rows)} | {c['won']} | {c['lost']} | {c['error']} "
            f"| {_avg([float(e.get('seconds') or 0) for e in rows])} |"
        )
    return "\n".join(lines).rstrip() + "\n"


# --- starting the service -----------------------------------------------------------

# Environment a started service keeps. Everything else, FIRECRAWL_API_KEY,
# FIRECRAWL_API_URL, saved-login paths and proxy settings included, is dropped.
_ENV_ALLOW = (
    "PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE",
    "TEMP", "TMP", "TMPDIR", "LOCALAPPDATA", "APPDATA", "PROGRAMDATA",
    "PROGRAMFILES", "PROGRAMFILES(X86)", "COMSPEC", "PATHEXT",
    "COMPUTERNAME", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "RUST_LOG",
)

_service: Optional[subprocess.Popen] = None
# Windows job object that ends the service with this process (kept open).
_job: Any = None


def _die_with_parent() -> None:
    """Linux, in the child before exec: SIGTERM when the server process dies.

    uvicorn re-raises SIGTERM after a graceful shutdown, so atexit handlers
    do not run; without this the service would outlive the server.
    """
    import ctypes
    import signal

    PR_SET_PDEATHSIG = 1
    ctypes.CDLL(None, use_errno=True).prctl(PR_SET_PDEATHSIG, signal.SIGTERM)


def _join_kill_on_close_job(proc: subprocess.Popen) -> None:
    """Windows: put the service in a job that is killed when this process ends."""
    global _job
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class Extended(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", Basic),
            ("IoInfo", ctypes.c_uint64 * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD
    ]
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")
    info = Extended()
    info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    JobObjectExtendedLimitInformation = 9
    if not kernel32.SetInformationJobObject(
        job, JobObjectExtendedLimitInformation, ctypes.byref(info), ctypes.sizeof(info)
    ):
        raise OSError(ctypes.get_last_error(), "SetInformationJobObject failed")
    if not kernel32.AssignProcessToJobObject(job, int(proc._handle)):  # type: ignore[attr-defined]
        raise OSError(ctypes.get_last_error(), "AssignProcessToJobObject failed")
    _job = job


def service_home() -> Path:
    raw = os.getenv("FIRECRAWL_LOCAL_HOME", "").strip()
    return Path(raw).expanduser() if raw else DEFAULT_HOME


def child_env(source: Optional[dict] = None) -> dict:
    """The environment for a service the router starts: allowlist plus cloud off."""
    source = dict(os.environ if source is None else source)
    env = {k: v for k, v in source.items() if k.upper() in _ENV_ALLOW}
    home = service_home()
    env.update(
        {
            "FIRECRAWL_CLOUD": "off",
            "FIRECRAWL_LOCAL_HOME": str(home),
            # A path with no file: no saved Firecrawl CLI login is read.
            "FIRECRAWL_CLI_CREDENTIALS": str(home / "no-login.json"),
            "FIRECRAWL_LOCAL_BROWSER": "never",
        }
    )
    return env


def service_command(binary: str, base: str) -> list[str]:
    parts = urlsplit(base)
    host = (parts.hostname or "127.0.0.1").strip("[]")
    port = parts.port or 80
    return [binary, "serve", "--browser", "never", "--host", host, "--port", str(port)]


def _probe_sync(base: str) -> tuple[str, str]:
    with _sync_client(_PROBE_TIMEOUT_S) as client:
        try:
            health = client.get(f"{base}/health")
        except httpx.HTTPError:
            return judge_probe(None, None)
        try:
            options = client.request("OPTIONS", f"{base}/v2/search")
        except httpx.HTTPError:
            options = None
        return judge_probe(health, options)


def _stop_service() -> None:
    global _service
    proc, _service = _service, None
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()


def startup(wait_s: float = _START_WAIT_S) -> str:
    """Start the service when FIRECRAWL_LOCAL_BIN is set, check it, say how it is.

    A service already listening on the port is used as it is when it passes
    the cloud check (one left over from an earlier run); one that fails it is
    reported and left alone, and the tier stays off. Returns the status line
    that was logged.
    """
    global _service
    base = base_url()
    if base is None:
        line = "Firecrawl Local tier: off"
        LOGGER.info(line)
        return line
    binary = os.getenv("FIRECRAWL_LOCAL_BIN", "").strip()
    status, why = _probe_sync(base)
    if binary and status == "down":
        home = service_home()
        home.mkdir(parents=True, exist_ok=True)
        log = open(home / "serve.log", "ab")  # noqa: SIM115 - lives as long as the child
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        extra: dict = {}
        if sys.platform.startswith("linux"):
            extra["preexec_fn"] = _die_with_parent
        try:
            _service = subprocess.Popen(
                service_command(binary, base),
                env=child_env(),
                stdin=subprocess.DEVNULL,
                stdout=log,  # never the router's stdout: it carries MCP over STDIO
                stderr=subprocess.STDOUT,
                cwd=str(home),
                creationflags=flags,
                **extra,
            )
        except OSError as exc:
            log.close()
            line = f"Firecrawl Local tier: could not start {binary}: {exc}"
            LOGGER.error(line)
            return line
        atexit.register(_stop_service)
        if sys.platform == "win32":
            try:
                _join_kill_on_close_job(_service)
            except Exception as exc:  # noqa: BLE001 - the next start adopts a leftover
                LOGGER.warning("Firecrawl Local: no kill-on-close job (%s); it may outlive the server", exc)
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline and _service.poll() is None:
            status, why = _probe_sync(base)
            if status != "down":
                break
            time.sleep(0.3)
        if _service.poll() is not None:
            status, why = "down", f"exited with code {_service.returncode}; see {home / 'serve.log'}"
    _set_state(status, why, base, quiet=True)
    if status == "up":
        started = " (started by this server)" if _service is not None else ""
        line = f"Firecrawl Local tier: on at {base}{started}, cloud hand-off off"
        LOGGER.info(line)
    elif status == "refused":
        line = f"Firecrawl Local tier: REFUSED at {base}: {why}"
        LOGGER.error(line)
    else:
        line = f"Firecrawl Local tier: not running at {base} ({why}); skipped until it is"
        LOGGER.info(line)
    return line
