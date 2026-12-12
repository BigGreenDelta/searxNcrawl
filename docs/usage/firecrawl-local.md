# Firecrawl Local tier

<!-- Updated: 2026-12-12 -->

[Firecrawl Local](https://github.com/firecrawl/firecrawl/tree/main/apps/local) (`firecrawl-local`) is Firecrawl's self-hosted engine: one binary that serves the Firecrawl v2 API on a loopback port. The fetch router uses it as a free tier, `local`, in two places:

- **Documents.** PDF and Office files (`.pdf`, `.docx`, `.doc`, `.xlsx`, `.xls`, `.pptx`, `.ppt`, `.odt`, `.ods`, `.odp`, `.rtf`, `.epub`) are read by Firecrawl Local before paid Firecrawl is asked. That covers document URLs and pages the `http` tier finds to be a PDF or Office file by content type or magic bytes, such as `https://arxiv.org/pdf/1706.03762`. The browser tiers are skipped for documents: they cannot read a download.
- **Second opinion.** When the `http` tier's text is a script shell, a partial page or an Amazon product frame, Firecrawl Local gets one try (default 10 s) before a browser is launched.

Without the service the tier is skipped and the chain runs as before.

## Documents

A document read by Firecrawl Local is accepted when:

- Firecrawl Local parsed it as a document (`metadata.engine` is `local-pdf` or `local-document`), not as an HTML page;
- it has any text. Documents have no `FETCH_MIN_CHARS` minimum: a one-page form is the whole document. The same holds for documents read by paid Firecrawl;
- for a PDF: fewer than half of its pages are scanned images, and it has at least 100 characters of text per page.

Firecrawl Local has no OCR. It reports scanned pages (`N page(s) of this PDF are scanned images`), and a PDF that fails the rules above goes on to paid Firecrawl, behind the usual spending guard. If that is declined, the local text comes back as a failed "incomplete page" with the text attached. A PDF with a few scanned pages is accepted with a warning that names them. A 404 ends the chain.

## Second opinion

Firecrawl Local fetches the page itself (formats `markdown` and `rawHtml`, browser mode `never`), and its page is taken only when it passes the checks the `http` tier faces: not a challenge page, at least `FETCH_MIN_CHARS` characters, not a script shell, not a partial page, and Firecrawl Local itself did not flag it as needing JavaScript. Product facts, the Amazon variant table and contact links are read from the HTML Firecrawl Local fetched. Its fetch sends no site session, so an Amazon sheet from it says it was fetched logged out. Pages that only scripts fill (loading placeholders, an empty app root) go straight to the browser.

Results come back with `fetched_via: local`; a second opinion also carries `second_opinion` with the reason the `http` text was set aside.

## Never Firecrawl cloud

By default Firecrawl Local hands blocked pages, searches and other routes to Firecrawl cloud (`FIRECRAWL_CLOUD=auto`). With a `FIRECRAWL_API_KEY` or a saved Firecrawl login in its environment that spends credits outside this server's spending guard. The router allows none of it:

- `FIRECRAWL_LOCAL_URL` must be a plain `http` loopback address (`127.0.0.1`, `::1`, `localhost`). Anything else turns the tier off.
- The router calls only `POST /v2/scrape`, never with an `Authorization` header, and ignores proxy variables for these calls.
- Before first use, again when it is used more than a minute after the last check, and each time it comes back after being down, the router checks that the service's cloud hand-off is off: `OPTIONS /v2/search` must answer `501 CLOUD_ONLY`. Firecrawl Local gives that answer itself, without contacting the cloud, only when `FIRECRAWL_CLOUD` is off; in `auto` or `search` mode it refuses the same request with a 403. Any other answer leaves the tier off and logs `Firecrawl Local ... refused`.
- A result Firecrawl Local marks `blocked` counts as a failure.

### Let the server start it (recommended)

Set `FIRECRAWL_LOCAL_BIN` to the binary. At startup the MCP server runs:

```text
firecrawl-local serve --browser never --host 127.0.0.1 --port <port of FIRECRAWL_LOCAL_URL>
```

with an environment built from an allowlist (`PATH`, `HOME`, `TEMP` and the like): no `FIRECRAWL_API_KEY`, no `FIRECRAWL_API_URL`, no proxy settings, plus `FIRECRAWL_CLOUD=off`, `FIRECRAWL_LOCAL_BROWSER=never`, `FIRECRAWL_LOCAL_HOME` and `FIRECRAWL_CLI_CREDENTIALS` pointing at a file that does not exist, so no saved login is read. Its output goes to `serve.log` in `FIRECRAWL_LOCAL_HOME`, never to the server's stdout. It ends with the server, also when the server is killed: on Linux through `PR_SET_PDEATHSIG`, on Windows through a job object that kills it when the server's handle closes. A service already listening on the port is used as it is when it passes the cloud check (for example one left over after the server was killed); one that fails the check is left alone and the tier stays off.

The startup log says how the tier is:

```text
Firecrawl Local tier: on at http://127.0.0.1:3002 (started by this server), cloud hand-off off
```

Browser mode `never` means Firecrawl Local needs no Chrome.

### Run it yourself

Start it with the cloud off and without the key, for example:

```bash
env -u FIRECRAWL_API_KEY FIRECRAWL_CLOUD=off firecrawl-local serve --browser never --port 3002
```

Its own startup line confirms it: `Firecrawl cloud is off (FIRECRAWL_CLOUD). Every request stays on this machine.` Do not run `firecrawl-local init` on the server: it adds MCP entries to the coding tools on that machine.

## Environment

| Variable | Default | Description |
| --- | --- | --- |
| `FIRECRAWL_LOCAL_URL` | `http://127.0.0.1:3002` | Base URL of the service, loopback only; `off` turns the tier off |
| `FIRECRAWL_LOCAL_BIN` | unset | Path of the `firecrawl-local` binary; when set, the MCP server starts the service |
| `FIRECRAWL_LOCAL_HOME` | `~/.cache/searxncrawl/firecrawl-local` | State folder and `serve.log` of a service the server starts |
| `FIRECRAWL_LOCAL_TIMEOUT` | `60` | Seconds for a document |
| `FIRECRAWL_LOCAL_SECOND_TIMEOUT` | `10` | Seconds for a second opinion |
| `FIRECRAWL_LOCAL_LOG_PATH` | `~/.cache/searxncrawl/firecrawl-local.jsonl` | Outcome log; `off` turns it off |

`FETCH_TIERS` names the tier `local`; leave it out to turn documents and second opinions off.

## The log

Each document read and each second opinion is one JSON line (rotating at 1 MB, five old files kept):

```json
{"time": "2026-12-12T08:04:41+00:00", "kind": "second_opinion", "host": "www.amazon.co.uk", "outcome": "won", "trigger": "script shell", "seconds": 1.9, "http_chars": 861, "local_chars": 27937}
{"time": "2026-12-12T08:04:36+00:00", "kind": "document", "host": "arxiv.org", "outcome": "ok", "document": "pdf", "seconds": 0.7, "engine": "local-pdf", "chars": 41552, "pages": 15}
```

- Documents: `outcome` is `ok`, `rejected` (with `reason`, such as a scanned PDF) or `error`.
- Second opinions: `outcome` is `won`, `lost` (with `reason`) or `error`. After a loss or an error, `final_tier` says which tier served the page in the end (`incomplete` or `none` if no tier did) and `after_seconds` how long the rest of the chain took.
- Only the host is logged, not the full URL.

The MCP tool `firecrawl_local_log(days)` summarises it: document reads, second opinions won and lost, times, and counts by host.
