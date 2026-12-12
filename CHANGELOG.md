# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- Firecrawl Local tier (`local`, free): PDF and Office files go to a `firecrawl-local serve` on a loopback port before paid Firecrawl. That covers document URLs (`.pdf`, `.docx`, `.xlsx`, `.pptx`, `.odt`, `.rtf`, `.epub` and the rest) and pages the `http` tier finds to be a PDF or Office file by content type or magic bytes, such as arXiv `/pdf/` links, which used to reach paid Firecrawl. Documents skip the browser tiers and have their own rule instead of `FETCH_MIN_CHARS` (any text counts, on paid Firecrawl too); paid Firecrawl stays last for scanned PDFs (Firecrawl Local's scanned-page count, or under 100 characters per page) and documents it cannot read. See [Firecrawl Local tier](docs/usage/firecrawl-local.md).
- Second opinion: when the `http` text is a script shell, a partial page or an Amazon product frame, Firecrawl Local gets one try (`FIRECRAWL_LOCAL_SECOND_TIMEOUT`, default 10 s) before a browser is launched. Its page is taken only if it passes the same checks; product facts, Amazon variants and contact links are read from its HTML. An Amazon UK product page that failed all three free tiers as a script shell came back in 4 s with the full page.
- Firecrawl Local never reaches Firecrawl cloud from the router: loopback URLs only, only `/v2/scrape`, no `Authorization` header, and a check that its cloud hand-off is off (`OPTIONS /v2/search` must answer `501 CLOUD_ONLY`) before use, again after a minute and after every outage. With `FIRECRAWL_LOCAL_BIN` set, the MCP server starts `serve --browser never` itself with an allowlisted environment: no `FIRECRAWL_API_KEY`, no saved login, `FIRECRAWL_CLOUD=off`. A service that is down is skipped.
- Each document read and second opinion is logged (`FIRECRAWL_LOCAL_LOG_PATH`, host only, no full URL); the new MCP tool `firecrawl_local_log(days)` summarises it.
- Amazon UK product pages list every variant with its own price. The page's HTML prices only the selected variant; the router reads its twister data (which ASIN is which colour, size or style) and asks Amazon's own swatch price call (`/gp/product/ajax/twisterDimensionSlotsDefault`, eight ASINs per call, at most 48 variants per page; calls go out one at a time across the server, a random 0.5 to 1.5 s apart, and answers are kept in memory for five minutes). A "Variants" table under the product facts has one column per option, then ASIN, price (with the struck-out price where there is one) and availability; when the price call fails the table stays, marked "not loaded". Only amazon.co.uk product pages with twister data make the calls, and the page is cached with its table. The product facts also show the delivery line.
- Amazon UK session support: `SITE_SESSIONS` accepts `amazon=op://<vault>/<item>/<field>`. The `http` tier then sends the session's amazon.co.uk cookies with the product page and the price calls. The first line of the product facts says whose prices and delivery dates the sheet shows, read from the page's own account greeting and Prime flag: logged in (Prime), or logged out with the reason, and then delivery dates are not Prime dates. Logged-in and logged-out sheets are cached apart; a logged-out sheet shown while a session is configured is not cached. `site-login --site amazon` can capture the session. Its login cookie names (`at-acbuk`, `sess-at-acbuk`) are not yet confirmed on a real login, so the cookies are sent even without them and the page's greeting decides. Only the page the chain returns gets variant prices, not every tier's attempt.
- AliExpress item route with your own session: set `SITE_SESSIONS` (`aliexpress=op://<vault>/<item>/<field>`) and the route reads the session from 1Password with `op read` at fetch time, into memory only, and loads the page in an off-the-record browser context with those cookies for AliExpress domains only. On Windows the service account token comes from the Credential Manager (`SITE_SESSIONS_OP_CREDENTIAL`, default `web-mcp/1password-service-account`) and goes only into the `op` child's environment. The sheet says whose prices it shows: `Your price (logged in)` per SKU, or new-shopper prices with the reason when there is no session, it has expired or it cannot be read. New `Bulk` column from `LADDER_PRICE` (`£5.11 each - £10.22 for 2`). Logged-in and logged-out sheets are cached apart; a logged-out sheet shown because the session could not be used is not cached. New MCP tool `site_sessions` (non-secret status). See [Logged-in site sessions](docs/usage/site-login.md).
- `site-login` command: log in to a site (AliExpress first) yourself in a Chromium window and keep the session in 1Password. It never types or submits anything; it finishes once the browser holds the site's login cookie (or on window close with `--accept-unconfirmed`). The cookies stay in an off-the-record browser context, are kept to the site's own domains, and go to `op item create` / `op item edit` on stdin as a concealed field. `--vault`, `--item` and `--field` pick the place, or the terminal asks; `site-login vaults` and `site-login items --vault` list names. Output is non-secret only: the `op://` reference, the cookie count and the login cookie's expiry date.
- `crawl_site`, and `crawl` with 5 or more URLs or 2 or more AliExpress item pages, run as MCP Tasks (SEP-2663, `fastmcp-tasks`) for clients that declare the tasks extension: the client gets a task id at once, polls for progress and the result, and `tasks/cancel` stops the crawl. Progress reports pages done (`crawl`) or pages crawled against `max_pages` (`crawl_site`), also as MCP progress notifications on synchronous calls. The Firecrawl spend question works inside a task (`input_required`, answered through `tasks/update`). Tasks live in Docket's in-process `memory://` store for 2 hours and do not survive a restart; `FASTMCP_DOCKET_URL` can point them at Redis. Other clients get the synchronous answer as before.
- The server publishes a `web` skill over the MCP Skills extension (SEP-2640, `skill://web/SKILL.md`): how to use the tools well, Reddit, MediaWiki, PMC and AliExpress tricks, what empty or `Blocked:` results mean, Firecrawl spend and output limits. Requires FastMCP 4.1.2 or later (the floor was 3.4.3).
- AliExpress page requests are paced and logged: they go out one at a time, a random 0.5 to 3 s apart (`ALIEXPRESS_GAP_MIN_S` / `ALIEXPRESS_GAP_MAX_S`), after the cache, so repeats within the cache day never wait. Each attempt (item route or fetch tier) is one JSON line in a rotating log (`ALIEXPRESS_LOG_PATH`, default `~/.cache/searxncrawl/aliexpress-fetches.jsonl`) with time, item id, tier, seconds, wait and outcome (ok / challenged / error). The new MCP tool `aliexpress_fetch_log(days)` summarises it: totals, challenge rate, by tier, by day and by hour. Description files, images and Firecrawl requests are not paced; nothing is retried or changed on a challenge.
- `crawl` gained `images` (default false): the images a site route lists in its `page_images` metadata (the AliExpress description images) come back as MCP image content blocks, JPEG with the long side at most 1568 px, each after a text line with its label and URL. Tall or wide banners are cut into tiles. `CRAWL_IMAGES_MAX` (default 30 blocks) and `CRAWL_IMAGES_MAX_BYTES` (default 12 MB) cap a call; what is left out is named with its URL. Pillow is now a direct dependency.
- AliExpress pages end with a numbered "Description images" list of every description image URL, marked OCR read or OCR skipped with the reason, so images the OCR budget left unread can still be opened.
- AliExpress item route: `/item/<id>.html` pages come back with every option group (with option images) and every SKU combination with price, sale price, currency and stock, the full seller description as Markdown, the specifications table, rating, orders, store and UK shipping, all in GBP. The route keeps the page's own `mtop.aliexpress.pdp.pc.query` answer in the stealth browser and fetches the description file. Description images are read by offline OCR (`rapidocr-onnxruntime`, models bundled) and the text is quoted under each image; `crawl` gained `ocr` (default true) to skip it, and OCR text is cached per image for 30 days. A slider CAPTCHA returns "blocked by AliExpress anti-bot" and ends the chain.
- Fetch router behind `crawl` and `search include_content`: each URL tries a Scrapling HTTP fetch (browser TLS fingerprint, trafilatura extraction), then Crawl4AI, then Scrapling's stealth browser, then Firecrawl. A tier is accepted when its page is not a challenge page and has at least `FETCH_MIN_CHARS` characters; a 404/410 ends the chain. `FETCH_TIERS` picks and orders the tiers.
- Firecrawl tier (`FIRECRAWL_API_KEY`) with a spending guard: once the billing period has used `FIRECRAWL_ASK_AT` credits (default 1450), each call asks the user through MCP elicitation: this page, keep going for the next `FIRECRAWL_GRANT_CREDITS` credits (default 100; the next prompt comes once usage reaches that ceiling), or no. The grant is dropped on restart or when usage falls (new billing period). On MCP 2026-07-28 connections, which have no server-initiated requests, `crawl` asks through an `InputRequiredResult` (SEP-2322) instead: one question covers every page in the call that needs Firecrawl, and on the client's retry those pages go straight to Firecrawl. No answer, no elicitation support or an unreadable usage API count as no. Searches never use the paid tier. The question names the pages, says the free fetchers could not read them, gives credits used and left, whether the spend is past the free allowance (`FIRECRAWL_FREE_CREDITS`, default 1500), how many days until the credits reset (from `billingPeriodEnd`), and the cost; the answers are "Yes, just this time", "Yes, and stop asking for the next N credits" and "No".
- HTTP transport: `MCP_BEARER_TOKEN` requires `Authorization: Bearer <token>` on every request; binding beyond loopback without it is refused.
- Firecrawl requests use `proxy: "auto"`, so blocked pages retry through Firecrawl's stealth proxy.
- `reddit_posts` and `reddit_thread` MCP tools. Listings come live from Reddit RSS (hot/new/top/rising/controversial), with the Arctic Shift archive as fallback; keyword and author search and full comment trees (nested, best first, collapsed branches counted) come from Arctic Shift. Archive query timeouts are retried; titles the archive caught while a moderator bot hid the post are recovered from the thread RSS.
- The `http` tier returns JSON (pretty-printed), XML, RSS/Atom and plain text as they are instead of escaped Markdown.
- The `browser` tier treats an HTTP 4xx/5xx response as a failure instead of returning the rendered error page; login walls ("log in to continue", old Reddit's) count as blocked.
- An `http` result that looks like a JavaScript shell (100 KB+ of HTML whose text is under `FETCH_SHELL_RATIO` of it, default 1%) no longer ends the chain: the browser tier renders the page, and the `http` text is only the fallback. AliExpress search pages went from 2 KB of banner text to the full listings.
- Product pages get a "Product facts" block above the text (title, rating and rating count, price, availability) read from the markup: Amazon's product widgets, otherwise schema.org `Product` JSON-LD. Text extraction used to drop the rating or pick up a carousel product's stars instead. Pages with 4,000+ characters of text never count as script shells (Amazon's 2.5 MB of HTML had tripped the check). Amazon search pages are replaced by one line per result: title, price, stars and rating count, recent sales, sponsored flag and a plain `/dp/` link.

- An `http` page whose extracted text is under `FETCH_MIN_COVERAGE` (default 25%) of the text the page shows also goes on to the browser: extraction had reduced store category pages to an intro paragraph and a contact page to its cookie banner. When the `http` text was a shell or partial and the browser comes back thin, stealth gets a try. If only that `http` text is left, it is returned with an "incomplete page" warning and is not cached.
- JSON-LD product data: several JSON objects in one script tag, `ProductGroup` variants (each with its price, plus the overall range), `AggregateOffer` and `priceSpecification` prices.

- On contact, about and support pages, `tel:` and `mailto:` links that the text conversion cut (they usually sit in the trimmed header or footer) are listed at the end as "Contact links on the page".
- Optional `vpn` fetch tier between stealth and Firecrawl (`FETCH_VPN_PROXY`, for example a local wireproxy exit): after a tier hit a block or challenge, the page is tried again through the VPN, http first, then the stealth browser. Off when the variable is unset; never used for pages that are only short.

### Changed
- The tool descriptions carry the `web` skill's caller tips, because Claude Code loads MCP skills only in interactive sessions (never in `claude -p` or the Agent SDK): `crawl` names the MediaWiki `?action=raw`, PMC S3 bucket, PubMed E-utilities and Thingiverse tricks, when to use `fresh`, that `Incomplete page` is a failure to retry with `wait_for`/`wait_ms`, one call for all URLs, no retries past a failure, logged-in vs new-shopper AliExpress prices and the `images=true` 25k-token limit; `crawl_site`, `search` and `reddit_posts` say how to keep results small or what the archive misses. The skill itself is unchanged.
- The server `instructions` are rewritten: they name every tool (the Reddit and AliExpress tools were missing), drop the You.com mention, state the `Blocked:` and empty-result rules and point to the `web` skill.
- AliExpress OCR runs in parallel: all description images download at once and are read on a worker pool shared by every crawl (`OCR_WORKERS` engines with `OCR_THREADS` onnxruntime threads each, sized to the physical cores; 4 x 2 on 8 cores / 16 threads). A wall-clock budget per page, `OCR_BUDGET_S` (now 15 s, download included), replaces the 12-image cap; `OCR_MAX_IMAGES` (now 60) stays as a safety cap. Images start in page order, so the budget skips the last ones. Cached images cost no budget.

### Fixed
- The `http` tier returned a `.docx` as a good page: 65 KB of ZIP bytes decoded as text. Documents now go to a document reader, and other binary bodies (images, archives, executables) fail as `binary content`.
- Amazon product pages sometimes come back to the `http` tier as the page frame only (header, footer and an empty `dp-container`, no title or price). That text passed every length check and was returned and cached; it now counts as a partial page and goes to a browser tier.
- Amazon product facts showed the unit price (`£2.90` per count) instead of the price when the pay price's `a-offscreen` span is blank, as on newer pages.
- AliExpress session: a login cookie on `aliexpress.us` no longer counts as logged in. AliExpress signs in there first; the route loads `aliexpress.com`, so a session saved before the login reached `aliexpress.com` showed new-shopper prices under a "logged in" label. The login check now looks at the main domain only, `site-login` waits for the login there (opening the home page once to let it carry over), and the sheet says plainly when a saved login is on the wrong domain.
- `site-login`: the login window no longer shows a tab that opens and closes every second. The wait loop read `storage_state()`, and Playwright opens a tab for each origin the window visited that has no tab open, to read its local storage; the loop now reads cookies only. The window now ends only when a login cookie appears or the person closes it: it no longer also waits for the page to leave the login host (AliExpress moves its login form from `login.aliexpress.com` to `www.aliexpress.com` at once).
- Windows: every full Chromium launch made a failed OS logon. Chromium tests at startup whether the account has a blank password with `LogonUser(<user>, "")`, unless the profile's `Local State` already holds the answer, and every launch used a throwaway profile. With a real password each test is a failed logon (event 4625), so about ten stealth-browser fetches in ten minutes locked the account running the server under a typical lockout policy, and WinRM and NTLM logons for that account failed with it. Each Scrapling `StealthyFetcher` launch (the stealth and vpn tiers, the AliExpress and Thingiverse routes) and each session capture now gets its own temporary profile whose `Local State` already records a non-blank password checked now, and Chromium skips the test. Crawl4AI's `chrome-headless-shell` never runs the test and is unchanged, as are other platforms.
- `remove_links=true` left a broken `![](` behind for every Markdown image; images are now removed whole.
- Script-rendered pages (parcel tracking, for example) came back as their shell: the browser tier captured the page as soon as any content area had 50 characters, so the router returned "Loading..." placeholders, unrendered `{{ item.track_number }}` templates or bare page chrome as `success`. The browser tiers now wait until the page text and its fetch/XHR requests settle (1.5 s unchanged, 5 s while placeholders show, 15 s cap inside the tier timeout; the browser tier's timeout is twice `timeout`). A shell detector sends such pages from `http` to the browser and from the browser to stealth; a page that is still a shell after that is returned as a failed "incomplete page" with its text, is not cached, and never triggers Firecrawl.
- Hash routes (`#/...`, `#!/...`) skip the `http` tier, which never sees the route, and are cached under their own key instead of sharing the bare page's entry.
- `crawl` gained `wait_for` (CSS selector, or `text:` plus visible text) and `wait_ms` (minimum wait, 0-30000 ms) for pages that need more than the settle wait; either one skips the `http` tier.
- Amazon's soft blocks count as challenge pages, not short pages: the "Click the button below to continue shopping" interstitial on product pages and the "503 - Service Unavailable Error" page (sent with HTTP 200) on search. They now escalate to stealth, the VPN tier and Firecrawl instead of coming back as `success`; a Firecrawl result with the same page is a failure.
- The spend question's `requestState` lived 10 minutes under a per-process key, so a late answer or a server restart failed with "Invalid or expired requestState". It now lasts a day, and `MCP_REQUEST_STATE_KEY` (32+ characters) keeps it valid across restarts.
- AliExpress's slider CAPTCHA ("CAPTCHA Verification", "drag the slider to verify", the `_____tmd_____/punish` redirect) counts as a challenge page instead of a thin one, so stealth and then Firecrawl (behind the spending guard) get their turn. Challenge markers are now also matched in the visible text, not only in the first 6 KB of HTML.
- A shell or partial `http` page no longer makes the chain skip Firecrawl as "a free tier returned the page". When nothing better comes back, or the spend is declined, the result is `status: failed` with an "Incomplete page" error, `metadata.incomplete`, and the partial text still attached; it is never cached.
- The `http` tier could return Scrapling's `markdown` method object as the page text when extraction found nothing (seen on Amazon's intermittent stub page).
- SQLite page cache (`FETCH_CACHE_PATH`, `FETCH_CACHE_TTL`, default one day); `crawl(fresh=true)` bypasses it.

## [0.33.2] - 2026-11-05

### Changed
- The PyPI homepage points to the project website, https://www.searxncrawl.io/, like the MCP Registry entry and the MCPB bundle.

## [0.33.1] - 2026-10-29

### Fixed
- Native and Arcade Docker images now run under Tini to reap orphaned Chromium children and forward shutdown signals. Rebuild existing images; custom containers need `--init`, Compose `init: true` or Quadlet `RunInit=true`. CI checks repeated real-browser MCP calls for zombie processes.

### Added
- Optional Arcade worker adapter pinned to the published `searxncrawl==0.33.0` package, with isolated search credentials, native crawl tools and a Debian container with Chromium. Requires a Playwright-compatible host; Arcade Cloud's current musllinux runner cannot install the package.

### Changed
- Correct repository docs for native MCP setup, opt-in HTTP header protection, optional Arcade deployment and current module behavior; remove roadmap text from the README.
- Document direct PyPI/MCPB installation and retire the unavailable Smithery publishing step following Smithery's API/CLI shutdown announcement.

## [0.33.0] - 2026-10-28

### Added
- `SEARXNG_EXTRA_HEADERS` for CLI/MCP search, including absolute or `~/` secret-file references. Invalid headers disable SearXNG without exposing values; You.com remains available.
- Search with page content in one call: MCP `search(..., include_content=true)` and CLI `search --include-content` crawl every result page and add its Markdown as `markdown`, or `crawl_error` when a page fails. The search results are returned either way.
- MCPB configuration for SearXNG basic auth, extra headers and result-field selection; the official MCP Registry marks extra-header configuration as secret.

### Changed
- Refresh the development lockfile: Crawl4AI 0.9.5, Playwright 1.64.1, FastMCP/FastMCP-slim 4.1.3, Authlib 1.9.1, Brotli 1.2.1 and Certifi 2026.10.23. Update pinned CI/publishing actions.
- Refresh search configuration, CLI/MCP, bundle/registry documentation and the root README.

### Fixed
- MCP `crawl` and `crawl_site` Markdown output: headings inside each page are shifted down one level (capped at `######`, code blocks untouched), so they no longer collide with the `# <url>` header of each page. The JSON `markdown` field is unchanged.

## [0.32.0] - 2026-10-15

**Upgrade note:** existing SearXNG-only setups must set `SEARXNG_URL` explicitly; there is no `http://localhost:8888` default any more. `SEARXNG_URL` must not embed credentials (`https://user:pw@host` is rejected); use `SEARXNG_USERNAME`/`SEARXNG_PASSWORD` instead.

### Added
- Multi-provider search: CLI `search` and MCP `search` query every configured provider (SearXNG, You.com) in parallel and return one merged list (conservative URL dedup, round-robin, results found by several providers first). A partial failure still returns the other providers' results.
- You.com provider, enabled by `YDC_API_KEY` (keyed API only; queries go to You.com, US). Requests use `POST /v1/search` with a JSON body. `safesearch` maps to `off`/`moderate`/`strict`; `language` maps to You.com's supported codes (`en-us` → `EN`; unsupported codes such as `zh` search without a language filter instead of failing with HTTP 422); pages beyond 10 return no You.com results; `content` falls back to the first snippet when the description is empty. HTTP 403 is reported as a missing key scope, separate from 401.
- Provider selection per call: MCP `providers` parameter, CLI `--providers searxng,youcom`.
- `providers` field on every result; the CLI markdown output shows it as a `**Sources:**` line.
- `searxncrawl setup` registers the MCP server with the installed coding agents (Claude Code, Codex, Gemini CLI, Cursor, VS Code, Claude Desktop) in one step. It shows each change, asks before applying it (`--yes` skips the prompt), backs up every file it touches, updates instead of duplicating on re-runs, and `setup --remove` unregisters again.
- `searxncrawl setup` can also store a You.com API key (`--ydc-api-key`, or a hidden prompt suggesting `$YDC_API_KEY`). The key is masked as `<hidden>` in everything `setup` prints, and `setup` warns when no search provider is configured.
- `server.json` for the official MCP Registry (`io.github.DasDigitaleMomentum/searxncrawl`). The release workflow now fails if its versions differ from `pyproject.toml`. See `docs/registry.md`.

### Changed
- **Breaking:** no `SEARXNG_URL` default any more (code, `docker-compose.yml`, `.env.example`); SearXNG is active only when `SEARXNG_URL` is set. Setups that relied on `http://localhost:8888` must set it explicitly.
- **Breaking:** `SEARXNG_URL` must be an http(s) URL without embedded credentials (`https://user:pw@host` and scheme-less values are rejected with a warning); use `SEARXNG_USERNAME`/`SEARXNG_PASSWORD` instead, both or neither.
- **Breaking:** unset `SEARCH_RESULT_FIELDS` now returns the normalized fields `title,url,content,publishedDate,providers`; the raw SearXNG payload passthrough ends, so fields such as `engine`, `score`, `suggestions`, `answers` are gone. Add `providers` to an existing `SEARCH_RESULT_FIELDS` to show attribution.
- **Breaking:** the CLI "Related searches" line (from SearXNG `suggestions`) is removed.
- Search errors are short per-provider reasons without secrets, URLs or response bodies (a SearXNG non-401 status no longer includes the response body).
- The Docker image is based on `python:3.14-slim` instead of `python:3.11-slim`.
- README rewritten around a demo, one-line agent setup and a comparison; installation, MCP server, CLI and Python API reference moved to `docs/usage/`.
- HTTP 429 from a search provider is retried once when `Retry-After` is at most 5 s and attempts remain (MCP `max_retries`; the CLI makes a single attempt and never retries). Otherwise the reason ends with `retry after Ns` or `try again later`.

### Fixed
- Pages could be captured mid-reload: the default config ran `window.location.reload()` in `js_code`, which Crawl4AI executes after `wait_for` without waiting for the new document. On docs.python.org this returned only `<head>` and failed as "Blocked by anti-bot protection". The reload now runs as a Playwright `after_goto` hook (`page.reload(wait_until="load")`), so `wait_for` and capture see the reloaded page. Custom configs and `js_code` overrides keep their previous behaviour (no reload).
- Content rendered into shadow DOM (e.g. MDN code examples) was missing from the markdown; `flatten_shadow_dom` is now enabled. Raises the minimum Crawl4AI version to 0.8.5, the first release with this option.
- Code samples lost `<` and `</` in the markdown: `PruningContentFilter` dropped Prism/highlight.js/CodeMirror token spans holding only those characters, so `<details>` became `details`. `<pre>`, `<code>` and CodeMirror's `.cm-content` are now exempt from pruning. Raises the minimum Crawl4AI version to 0.9.1, the first release with `preserve_tags`/`preserve_classes`.
- Every crawl failed with `CrawlerRunConfig.__init__() got an unexpected keyword argument 'flatten_shadow_dom'` when the code ran against Crawl4AI < 0.8.5 (e.g. a stale virtualenv). `flatten_shadow_dom` is now passed only if the installed Crawl4AI supports it; otherwise a warning is logged and shadow DOM content is skipped.
- Shadow DOM flattening corrupted pages whose text contains `<`, `>` or `&`: Crawl4AI's `flatten_shadow_dom.js` writes text nodes back unescaped, so text such as `<details>` was re-parsed as markup. Closing tags vanished from HTML code samples, and the broken tree defeated `target_elements`, pulling site navigation into the markdown (MDN: 38 kB with nav instead of 22 kB of article). The script is now patched at import to escape text nodes.

### Security
- nltk is no longer installed from `uv.lock` or in the Docker image. It has an unpatched advisory ([GHSA-8mgp-746c-j5xp](https://github.com/advisories/GHSA-8mgp-746c-j5xp), all versions up to 3.10.3) and comes in only through crawl4ai, which imports it in chunking and legacy helpers that searxNcrawl does not use. `pip`/`uvx` installs from PyPI still pull it in through crawl4ai's metadata; the affected functions are not called there either.

## [0.31.0] - 2026-10-09

### Added
- Zero-setup runs with `uvx`: `uvx --from git+https://github.com/DasDigitaleMomentum/searxNcrawl searxncrawl` starts the MCP server without a clone or virtualenv. (refs #14)
- Playwright's Chromium is installed automatically once per process before the first browser launch if it is missing (`python -m playwright install chromium`, idempotent; output goes to stderr so MCP stdio stays clean). Disable with `PLAYWRIGHT_AUTO_INSTALL=false`. (refs #14)
- `searxncrawl` console script as an alias for `crawl-mcp`, so the package name doubles as the MCP server command.

### Fixed
- Single-page crawls no longer time out on pages without a `<main>` element (e.g. example.com). The `wait_for` condition now accepts any `MAIN_SELECTORS` area (`article`, `[role='main']`, `.markdown-body`, …) with more than 50 characters and falls back to the page body after a 3 s grace period once the document has loaded, instead of waiting for the 30 s page timeout.

## [0.30.0] - 2026-07-15

### Added
- `--allowed-hosts` for configuring trusted HTTP `Host` headers when exposing the MCP server through Docker, a reverse proxy, or another remote deployment. Comma-separated values are normalized before being passed to FastMCP. (closes #25)
- Documented FastMCP's existing `FASTMCP_HTTP_ALLOWED_HOSTS` JSON-list environment setting as the environment-based alternative.

### Changed
- Raised the FastMCP minimum version from 2.0.0 to 3.4.3 so the declared dependency range guarantees support for the Host/Origin guard configuration used by searxNcrawl.
- `--cors-origins` now configures both FastMCP's request-time Origin allowlist and Starlette's CORS response middleware.

### Fixed
- Restored configurable remote HTTP access after FastMCP 3.4.3 introduced Host/Origin protection that rejected non-loopback Host headers with HTTP 421 when binding to `0.0.0.0`. Secure defaults remain active unless an allowlist is explicitly configured. (closes #25)

## [0.25.0] - 2026-07-03

### Added
- `SEARCH_RESULT_FIELDS` environment variable to control which fields are returned per search result (MCP + CLI). Default recommended value: `title,url,content,publishedDate`. Unset = all SearXNG fields (backward-compatible). Available fields: title, url, content, publishedDate, engine, score, category, img_src, thumbnail. (closes #23)
- `LOG_LEVEL` environment variable for MCP server log verbosity (DEBUG, INFO, WARNING, ERROR, CRITICAL). Controls both root logger and uvicorn/FastMCP log level via `mcp.run(log_level=...)`. Default: INFO. (closes #24)
- Version logging at MCP server startup (`searxNcrawl v0.25.0 starting`).

### Changed
- MCP `crawl()` default timeout reduced from 30s to 15s for faster feedback on unresponsive pages.
- README: corrected Docker Compose SearXNG documentation (SearXNG is not bundled, must be provided separately).

### Fixed
- `.env` is now loaded before logging configuration, enabling `LOG_LEVEL` to take effect at startup.

## [0.24.2] - 2026-05-29

### Changed
- Restructured README from 731 to 291 lines with Quick Start, feature matrix, and compact sections.
- Extracted MCP tool reference, output format details, and session capture guide to `docs/usage/`.
- Docker Compose promoted to first-class installation path with SearXNG included.

## [0.24.1] - 2026-05-28

### Fixed
- Corrected BFS→DFS documentation references in README, MCP tool docstring, CLI help text, and module docstring to match the actual `DFSDeepCrawlStrategy` implementation (closes #18).

## [0.24.0] - 2026-05-28

### Fixed
- Prevented MCP stdio protocol corruption from noisy Crawl4AI initialization output by disabling verbose defaults in `build_markdown_run_config()` and `build_discovery_run_config()`.
- Hardened MCP stdio startup for Windows and other non-UTF-8 locales by forcing UTF-8 stdio encoding with replacement error handling.

## [0.23.0] - 2026-05-28

### Added
- CORS support for HTTP transport via `--cors-origins` flag, enabling browser-based MCP clients to connect.

### Fixed
- Shared `.env` config loading between CLI and MCP server for consistent environment resolution.

## [0.22.0] - 2026-04-08

### Added
- Configurable timeout parameters for MCP tools:
  - `crawl(..., timeout: int = 30)` — per-page timeout in seconds
  - `crawl_site(..., timeout: int = 120)` — overall site timeout in seconds
  - Validation: `timeout >= 1` with `ValueError("timeout must be >= 1")`
- Elapsed-time logging for all crawl paths:
  - Per-URL completion and timeout logs in `crawl_page_async()` and `crawl_pages_async()`
  - Batch total elapsed log after `crawl_pages_async()` completes
  - Site crawl completion and timeout logs in `crawl_site_async()`
  - Search success/failure elapsed logs in MCP `search()` tool
- Search retry with exponential backoff for `httpx.RequestError`:
  - Default 3 attempts (2 retries) with configurable `max_retries`
  - `httpx.HTTPStatusError` remains non-retry (fails immediately)
- Unit tests for timeout handling and search retry (`tests/test_timeout.py`):
  - Single-page timeout test (`crawl_page_async`)
  - Batch timeout isolation test (`crawl_pages_async`)
  - Site timeout graceful result test (`crawl_site_async`)
  - MCP structured timeout output test (`crawl_site`)
  - Search retry and non-retry path tests (`search`)

### Changed
- Switched site crawling from BFS to DFS strategy:
  - Eliminates non-deterministic empty pages caused by Crawl4AI's concurrent
    `arun_many()` racing against `wait_for` predicate timeouts
  - DFS processes URLs one at a time (like stable single-page path)
  - Preserves `js_code` reload for lazy-load and bot-protected sites
  - Before: 5/10 pages empty on docs.agno.com (BFS)
  - After: 10/10 pages successful (DFS)
- Added `page_timeout=30000` to Crawl4AI run config (was 60000ms default)
  for faster failure detection on stuck pages
- Changed discovery config `wait_until` from `networkidle` to `domcontentloaded`
  for faster initial page readiness

### Fixed
- Graceful timeout handling in `crawl_site_async()` — returns structured
  `SiteCrawlResult` with error entry instead of raising `TimeoutError`
- Defensive MCP timeout catch in `crawl_site` tool — returns structured
  failed output via `_format_output()` for consistent JSON/markdown contracts
- Per-URL timeout isolation in `crawl_pages_async()` — timeout on one URL
  produces failed `CrawledDocument` without affecting other URLs in batch

## [0.2.1] - 2026-02-28

### Added
- Switchable markdown dedup mode across crawl surfaces:
  - CLI: `crawl --dedup-mode {exact,off}` (default: `exact`)
  - MCP tools: `crawl(..., dedup_mode=...)` and `crawl_site(..., dedup_mode=...)`
  - Python API: `crawl_page(_async)`, `crawl_pages(_async)`, and `crawl_site(_async)` accept `dedup_mode`
- New exact intra-document markdown dedup core with per-document dedup metrics in metadata:
  - `dedup_mode`, `dedup_sections_total`, `dedup_sections_removed`, `dedup_chars_removed`, `dedup_applied`
- Non-destructive dedup guardrail metadata and warning signal fields:
  - `dedup_guardrail_checked`, `dedup_guardrail_triggered`, `dedup_guardrail_reason`
  - `dedup_guardrail_section_removal_rate`, `dedup_guardrail_section_rate_threshold`
- Integration and regression test coverage for dedup behavior and parameter propagation across builder/API/CLI/MCP paths.
- Authenticated crawling MVP with `storage_state` support across:
  - CLI: `crawl --storage-state <path>`
  - MCP tools: `crawl(..., storage_state=...)` and `crawl_site(..., storage_state=...)`
  - Python API auth threading in page/pages/site crawl functions
- Isolated session capture flow via `crawl-capture` with explicit outcomes (`success`, `timeout`, `abort`).
- CDP-based session export flow in `crawl-capture` for real Chrome/Chromium sessions:
  - `--cdp-url` to connect to an existing browser started with `--remote-debugging-port`
  - `--list-sessions` to enumerate selectable sessions in CLI
  - `--cdp-session <index>` for deterministic export selection
  - `--select` for interactive CLI selection before export
  - Compatible with login providers that often block automated-browser sign-in (for example Google)
- Auth/capture test coverage for resolver behavior, API/CLI/MCP auth propagation, and capture lifecycle.

### Fixed
- Resolved duplicate markdown blocks by improving exact dedup section segmentation around heading boundaries.

### Changed
- Updated README documentation for dedup controls, defaults, metadata fields, and usage examples.
- Updated README and module docs for authenticated crawling and isolated session capture usage.
- Expanded README intro/features to highlight CDP-assisted auth capture as part of the authenticated crawling story.
- Added step-by-step user guidance for both capture modes:
  - manual capture flow (`--start-url` + `--completion-url`)
  - running-browser CDP export flow (`--cdp-url` + list/select/export)
- Kept crawler extraction selectors/configuration unchanged while introducing dedup controls (no selector/config drift).
- Preserved crawler extraction/runtime defaults while adding auth + capture support (no wait/SPA/persistent-session default drift).

## [0.1.1] - 2026-01-26

### Fixed
- Added explicit `name: searxncrawl` field for Dockge compatibility
- Converted docker-compose.yml to block-style YAML for better editor support

---

## [0.1.0] - 2026-01-26

### Added
- Initial release of searxNcrawl MCP Server
- Health check configuration in `docker-compose.yml` for container monitoring
- **Web Crawling Tools:**
  - `crawl`: Crawl one or more URLs and extract markdown content
  - `crawl_site`: Crawl entire websites with BFS strategy, depth/page limits
- **Web Search Tool:**
  - `search`: Search the web using SearXNG metasearch engine
- Output format options: `markdown` (default) and `json`
- `remove_links` option to strip URLs from markdown output
- Support for both STDIO and HTTP transports
- Docker and Docker Compose support
- CLI tools: `crawl`, `search`, `crawl-mcp`
- Environment-based configuration for SearXNG (URL, auth)
- Comprehensive README with usage examples

### Technical Details
- Built on [crawl4ai](https://github.com/unclecode/crawl4ai) for headless browser crawling
- Uses Playwright with Chromium for JavaScript rendering
- FastMCP for MCP protocol implementation
- httpx for async HTTP requests to SearXNG
