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

An eligible public 10-K or 10-Q receives a publication record in the same
SQLite transaction as its verified payload. That record binds the PO
authorization ID, CIK, accession, original hash and payload hash. Public
reads validate it and the report's evidence again. Search, report lists,
default and version-specific reads work from the release seed and these
approved rows with SEC disabled, including when the issuer-directory file
is missing. A release seed takes precedence for the same accession. The
public reader never opens the pilot database. Unmarked research rows, isolated
pilot results and pending amendments are excluded.

One worker and a persistent process lock prevent duplicate cross-process
research. A durable active-task reservation is released on restart; completed
verified report versions are stored transactionally in a separate report
database and survive process interruption. Re-submitting an accession already
verified in that store returns `already_verified`. If writing the optional
summary cache fails after a report commit, the verified report remains
readable and appears in reports/default-reader queries.

The production research path uses the verified local directory for both search
and issuer validation. Only an explicit request via the existing report
button can start a public research task. Each task has at most four SEC
request attempts: submissions, at most one history page, Company Facts and
one original filing. A missing history page leaves the coverage marked partial.
The network admission window closes after 110 seconds. The supervising
process terminates the worker and its parser at the 120-second wall deadline.
Python's HTTP timeout still limits socket inactivity. The parser has its own
25-second hard timeout and Linux isolation. An interrupted reservation is
recovered on restart, and transactionally committed reports survive.

The shared daily budgets stay at three research tasks and sixteen official
SEC requests. The per-issuer cooldown is 30 minutes after an attempt and six
hours after a verified result. The parent processes one public task at a time
without a queue. The approved release and volume stay in the current region
with the same compute size, same storage and automatic sleep behavior.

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

### Shared research state and rollback

The production entrypoint prepares `/data/sec-shared/budget.sqlite` and
`/data/sec-shared/research-worker.lock` before dropping to UID/GID 10001.
Public research and both operator research commands use that ledger and lock.
`/data/maintenance` and its private pilot data remain root-only.

On an existing volume, startup takes the old research locks, recovers any
SQLite journal, checkpoints committed WAL pages and moves the entire ledger
within the mounted volume. Daily spend, filing cooldowns, pilot attempts,
consumed authorizations and the upstream stop move together. A root-only
pointer at the old path supports operator readback of the same ledger. Startup
refuses conflicting databases or a missing migrated ledger instead of choosing
a copy or resetting the budget. If startup refuses, keep SEC disabled while
inspecting the existing volume. Leave the ledger and stop state intact.

To turn off research, use the reviewed image with SEC disabled. If rollback
requires an older image, run it with SEC disabled and leave the compatibility
pointer in place. Do not run research commands from that older image.

## Offline end-to-end evidence

`PublicSECResearchE2ETests` exercises the actual `PublicResearch`, SEC client
budget wrapper, discovery, parser, verification, SQLite store, public search,
default reader, report list, and restart recovery. Its transport is an
in-memory deterministic fixture and fails on any URL outside the fixture;
it does not contact SEC. The tests cover an unconfigured issuer, verified
report persistence, default report resolution after search, no repeat fetch
for a verified accession, an interrupted task reservation, 403/429 backoff,
stale-directory fallback, exhausted request budget, and bounded cache growth.

The production-image CI also seeds the pre-fix root-only ledger layout with
committed WAL records. With external networking disabled, it boots the
production entrypoint, checks HTTP and private-directory permissions as UID
10001, compares the entire ledger before and after migration, restarts with
the existing stop still in place, then starts the same volume with SEC off.

In an offline fixture measurement using the project SQLite stores, source
cache, report store, published seed, and ledger occupied 208,896 bytes total
(204 KiB). This is a local synthetic-fixture measurement, not the Fly volume's
actual usage. Production SEC remains disabled, and this PR does not wake or
inspect the production machine. An approved live test should measure database
files and `/data` directly before and after the single request.

## Continuous public operation

Committed Fly configs keep `HIWD_PUBLIC_RESEARCH_ENABLED=0`. The protected
release workflow supports the original `single` window and a separate
`continuous` mode. The [Amazon acceptance](https://github.com/hiwdx/company/pull/28#issuecomment-7315466860)
records the real one-task validation. This continuous feature is verified
offline until the PO approves its operating scope and release.

The reader resolves existing approved reports locally. With continuous mode
enabled, an explicit click can discover and verify the latest supported filing.
The existing report selector also lists discovered filings within the most
recent three 10-Ks and four actual 10-Qs from the observed official history.
Selecting one shows that verification is pending. The existing research
button requests that accession. Amendments need separate evidence review.
A 6-K does not count as a 10-Q. An incomplete SEC history can yield fewer
options. Discovery and verification fetch one selected filing per task.

A fresh cached latest filing and a verified explicit accession are reused
without reserving a task or sending a request. An explicit refresh after the
cache expires may check the latest filing. The durable issuer cooldown remains
six hours after verification and thirty minutes after unsuccessful admission
to research. Interrupted continuous tasks retain their cooldown after restart.
The service keeps one task active with no queue, at most four SEC requests
and 120 seconds per task, and three tasks and 16 requests per UTC day. It
uses the installed directory snapshot for discovery.

### Enable after PO approval

After PM review and successful main CI, the PO approves the exact main SHA,
the `sec_10k_10q` scope and a project SEC contact for continuous operation.
Set the reviewed `HIWD_PUBLIC_SEC_RESEARCH_APPROVED_SHA` and
`HIWD_PUBLIC_SEC_RESEARCH_OPERATION` to a JSON object with these fields.

| Field | Value |
| --- | --- |
| `authorization_id` | Recorded approval reference for this release |
| `release_sha` | Exact approved main SHA, 40 lowercase hex characters |
| `scope` | `sec_10k_10q` |

Provide the separately authorized `SEC_USER_AGENT` as an app secret.
Dispatch the existing workflow with `public_sec_research=true`,
`sec_research_mode=continuous` and the exact `reviewed_sha`. The existing
`public-alpha` approval still applies. Each admitted public task receives a
unique task ID tied to the release approval, issuer and target in the ledger.
A report's immutable public approval binds that task to the verified bytes.
Temporary pilot contact authorizations are separate.

### Stop new research immediately

Use the existing Fly operator access to the original Machine.

```sh
fly ssh console -a hiwd-company-alpha --machine 891165dc674048 \
  -C 'python -m hiwd_company.maintenance --stop-public-research'
```

The command records the stop on the mounted ledger. It uses no SEC requests
and needs no deploy or app restart. New admissions and later upstream
requests consult this stop. An already transmitted request can finish. The
worker rechecks admission before publishing new evidence. The original
read-only reader and previously approved shares stay available. The stop
survives restart and UTC rollover.

After the PO records approval to resume, the operator can clear the manual
stop with the same command path and
`--resume-public-research <PO-approval-reference>`. This does not remove a
persistent upstream 403 or 429 stop. Keep research closed while investigating
an upstream denial. For a release rollback or withdrawal of operating scope,
use `public_sec_research=false` in the approved workflow, remove the
corresponding activation configuration and contact secret, and retain the
volume and ledger.
