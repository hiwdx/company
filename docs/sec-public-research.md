# SEC issuer discovery and on-demand research

## Scope and current support

The existing gated research path can search the official SEC issuer directory,
verify a candidate against its submissions record, and request one filing at
a time. No issuer-specific configuration, paid data provider, or paid model is
used. Only facts accepted by the original-document and Company Facts
verification pipeline become readable financial facts. Unverified filings
remain linked to their official source.

With public SEC research disabled, the public reader can search an installed
SEC directory snapshot using issuer names or tickers. Published issuers open
their current reports. Directory-only issuers have an empty report list.
`/api/search` identifies directory matches with `scope=sec_directory_cache`
and reports the observation date and freshness. A snapshot older than one day
remains searchable and is marked stale. A missing or invalid snapshot falls
back to the reviewed catalogue and returns the corresponding directory status.
The existing search and report views display these results. Research endpoints
remain closed in this mode.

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

The candidate release artifact contains one Adobe 10-Q from the accepted
Issue #23 pilot. Its six financial measures and comparative values remain in
the verified schema, with SEC anchors, periods, currency, taxonomy, source
hash, and Company Facts receipt. Publication strips narrative text and
segment figures. A separate, hash-pinned PO authorization record binds the
public-release instruction to this exact report file, source-document SHA,
pilot run ID, pilot evidence comment, and PM acceptance comment. PM acceptance
of the reported pilot is not represented as an independent reading of the
Fly database or SEC original. This remains one report, not complete Adobe
history. The 3 annual / 4 interim acquisition plan is unchanged and fetches
at most one selected filing in a user-requested task.

For supported forms, SEC submissions metadata and the canonical filing are
rechecked before extraction. The parser runs in a separate no-network process;
when `HIWD_REQUIRE_PARSER_SANDBOX=1`, that worker invokes the Linux isolation
routine before parsing. The release startup sets this requirement when public
research is enabled. The public-alpha GitHub workflow runs the parser test
inside the production container with external networking disabled and the
required isolation flag set.

## Fetching, caching, recovery, and limits

### Install a directory snapshot from the accepted Issue #23 cache

The public process reads `/data/sec-directory.snapshot.json` at startup. To
prepare it, an operator with access to the existing volume compares the saved
directory GET receipt with the accepted pilot attempt in the separate budget
ledger. Use the directory SHA-256 from that attempt, for
`https://www.sec.gov/files/company_tickers_exchange.json`. Review its HTTP
status, observation date, byte count and issuer-directory scope. Export the
single approved response:

```sh
python -m hiwd_company.offline_directory \
  --database /data/maintenance/adbe-pilot/sources.sqlite \
  --expected-sha256 "$REVIEWED_DIRECTORY_SHA256" \
  --output /data/sec-directory.snapshot.json
chown 10001:10001 /data/sec-directory.snapshot.json
```

The export opens the cache read-only and copies a single bounded body and
whitelisted receipt. The reader validates the official URL, date, response size,
hash and expected SEC fields again. No credentials or other cached resources
are included. The public process opens the isolated snapshot and its existing
published report database. Apply the snapshot at the next approved application
start. Roll back by restoring the prior snapshot or removing it before the next
start to resume the reviewed catalogue. Export and lookup make zero SEC
requests and consume no research budget.

### Separately gated network research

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

The active release seed is overlaid read-only with the shared research store.
This lets the discovery pipeline recognize a report already verified and
published in the current release without copying release data into a
rollback-sensitive cache or fetching the known report's original/Company
Facts again. Explicit research requests for an accession already in the active
seed return `already_verified`.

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

## Production switch and activation boundary

Both Fly configurations and the release resource guard keep
`HIWD_PUBLIC_RESEARCH_ENABLED=0`. The feature implementation and approved
Adobe seed do not change that setting. Opening SEC directory refresh and
public on-demand research in production requires a separate PO decision and a
later reviewed release. Cached issuer-directory search is available with this
switch off once the separately verified snapshot is installed.
When network research is separately enabled, requests continue to use the
existing shared cache, daily budget, request limit, issuer cooldown, task
deduplication, failure backoff, storage caps, and automatic machine sleep.

No credentials are stored in GitHub. No paid services or Cloudflare services
are introduced.
