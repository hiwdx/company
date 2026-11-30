# SEC issuer discovery and on-demand research

## Scope and current support

The public reader can search the official SEC issuer directory, verify a
candidate against its submissions record, and request one filing at a time.
No issuer-specific configuration, paid data provider, or paid model is used.
Only facts accepted by the existing original-document and company-facts
verification pipeline are stored as readable financial facts. Unverified
filings remain linked to their official source.

Automated numeric extraction currently supports 10-K and 10-Q only. The
acquisition plan lists the latest three annual filings and latest four
quarterly filings found in a rolling 1,100-day submissions window. It reports
which accessions are already verified and which remain pending. Each user
request selects at most one accession; already verified accessions are read
from the shared store, so they do not trigger filing-content requests. The 20-F entries
are identified, but automatic numeric extraction is not enabled for them.
Foreign interim candidates from 6-K are listed for review and are not counted
as interim reports until the official filing content establishes that role.
The current code does not fetch or numerically parse 20-F or 6-K. Those forms
remain official-source navigation until separate adapters and reconciliation
tests are reviewed. Therefore, the 3 annual + 4 interim target is a staged
coverage plan, not a claim that seven reports are automatically materialized.

For supported forms, SEC submissions metadata and the canonical filing are
rechecked before extraction. The parser runs in a separate no-network process;
when `HIWD_REQUIRE_PARSER_SANDBOX=1`, that worker invokes the Linux isolation
routine before parsing. The release startup sets this requirement when public
research is enabled. The public-alpha GitHub workflow runs the parser test
inside the production container with external networking disabled and the
required isolation flag set.

## Fetching, caching, recovery, and limits

Searches use the SEC company/ticker/exchange directory. The shared cache keeps
fresh results, serves an older cached directory during a blocked refresh, and
records a persistent per-URL backoff. SEC 403/429 responses stop subsequent
upstream requests and use a one-day backoff; ordinary source failures use a
two-minute backoff. A stale result is labeled stale and includes the refresh
failure. Retries during backoff do not make another upstream request.

Reads and refreshes are distinct. `/api/reader` and `/api/reports` read already
stored verified reports directly. A research submission with an explicit
accession reuses that report when present. A submission without an accession
is the controlled discovery refresh: a fresh six-hour research summary is
reused, and an expired or missing summary may refresh official directory and
filing metadata subject to the existing daily budgets and issuer cooldown.
Finding new disclosures does not require re-fetching a known filing's
financial facts or original document.

One worker and a persistent process lock prevent duplicate cross-process
research. A durable active-task reservation is released on restart; completed
verified report versions are stored transactionally in a separate report
database and survive process interruption. Re-submitting an accession already
verified in that store returns `already_verified`. If writing the optional
summary cache fails after a report commit, the verified report remains
readable and appears in reports/default-reader queries.

Each task has a 195-second SEC request-admission window. Requests start only
while time remains; the HTTP timeout is capped at 12 seconds and by the
remaining window. A response that returns after the deadline is discarded,
and the client deadline is cleared in a `finally` block at task exit. The
parser subprocess has its own 25-second hard timeout. Python's HTTP socket
timeout is an inactivity timeout, not a strict total wall-clock limit for a
slow-trickling response; this implementation therefore does not claim a hard
end-to-end 240-second ceiling. An interrupted task reservation is recovered
on restart, and only transactionally committed verified reports survive.
Existing daily
budgets remain unchanged: at most three research tasks and sixteen official
SEC requests. The normal per-issuer cooldown is 30 minutes after an attempt
and six hours after a verified result. No background market-wide crawl is
performed.

SQLite `max_page_count` limits apply to each database's main file. The
sidecar-inclusive byte counts below are observations; their sum is not a hard
volume quota:

| File | Limit |
| --- | ---: |
| Source cache and research summaries | 128 MiB |
| Cached source bodies within that database | 96 MiB |
| Verified report store | 512 MiB |
| Request ledger | 8 MiB |
| Published reviewed seed | 64 MiB |
| Sum of the four main-file page caps | 712 MiB |

The cache evicts older source bodies when its logical body budget is reached.
When a cache write cannot fit, a valid live response can still be processed
without caching. A report-store or ledger limit fails closed: no partial report
is published and existing verified reports remain intact. The published seed
database is rebuilt from the current release artifact into a capped staging
database and atomically replaces the previous seed only after validation.
This keeps A→B→A release rollback isolated; obsolete artifact-hash seed caches
are removed under the startup lock to free space, while the stable current seed
is preserved until replacement succeeds. The old and staging main files can
coexist during a rebuild (up to another 64 MiB); a crash-left staging file is
removed on the next start. WAL, journal and shared-memory sidecars,
temporary SQLite files, and other `/data` files are outside the page caps. The
internal storage measurement counts the current DB sidecars, staging family,
and any legacy artifact files still present; it does not assert a hard total
volume limit.

## Offline end-to-end evidence

`PublicSECResearchE2ETests` exercises the actual `PublicResearch`, SEC client
budget wrapper, discovery, parser, verification, SQLite store, public search,
default reader, report list, and restart recovery. Its transport is an
in-memory deterministic fixture and fails on any URL outside the fixture;
it does not contact SEC. The tests cover an unconfigured issuer, verified
report persistence, default report resolution after search, no repeat fetch
for a verified accession, an interrupted task reservation, 403/429 backoff,
stale-directory fallback, exhausted request budget, and bounded cache growth.

In an offline fixture measurement using the project SQLite stores, source
cache, report store, published seed, and ledger occupied 208,896 bytes total
(204 KiB). This is a local synthetic-fixture measurement, not the Fly volume's
actual usage. Production SEC remains disabled, and this PR does not wake or
inspect the production machine. An approved live test should measure database
files and `/data` directly before and after the single request.

## Production switch and minimum Fly SEC test proposal

Both Fly configurations keep `HIWD_PUBLIC_RESEARCH_ENABLED=0`. No SEC request
was made by this change. Public automatic research must remain off until a
separate PO authorization is recorded.

The smallest useful live check should be a separately approved one-shot test
on the existing machine and volume, with no change to DNS, VM count, volume,
or public feature switch:

1. Record UTC time, current release SHA, SEC switch state, machine state, and
   `/data` free/used bytes before the request.
2. Use the already PO-authorized project contact in the SEC User-Agent and
   perform exactly one GET to the official SEC company/ticker/exchange
   directory. Do not retry on 403, 429, DNS, TLS, or timeout failure.
3. Record response status, SEC Date, content type, byte count, SHA-256, elapsed
   time, daily-budget delta, cache-database delta, and `/data` usage after.
4. Confirm the request came only from the existing Fly app, the official SEC
   hostname was used, no report task or public automatic-research switch was
   enabled, and the app returned to auto-stop behavior.
5. Keep the global stop switch engaged after any 403/429. Report the result to
   PM/PO before considering a later, separately approved filing test.

This is a proposal only; it is not executed by this PR. No credentials are
stored in GitHub, no paid services are introduced, and no Cloudflare service
is used.
