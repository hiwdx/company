# SEC issuer search and on-demand research

This change connects the existing public reader to the reviewed SEC directory,
submission history, filing parser, verification store, and persistent request
ledger. It uses no issuer-specific configuration and adds no paid provider.

## Request flow

1. A company search uses the cached SEC company/ticker/exchange directory. It
   verifies the issuer against the submissions record before accepting a filing.
2. Selecting an issuer with no verified report submits one background research
   task. The reader shows only reports accepted by the existing filing and
   financial verification pipeline. A report that cannot be verified remains
   unavailable, while its official SEC filing can still be opened directly.
3. Verified facts retain the official filing URL, accession, original hash,
   XBRL/company-facts receipt, metric semantics, and source anchors already
   required by the reader.
4. The shared SQLite source cache, report store, and daily budget ledger live on
   the existing `/data` persistent volume. One research worker is allowed.

The API accepts only a CIK and optional SEC accession, limits the JSON body to
512 bytes, requires same-origin HTTPS for research submission, and rejects
caller-supplied URLs. Existing global and per-source public request limits
remain in force. SEC requests are restricted to the existing official SEC
hosts and canonical filing paths. Redirects are not followed. A 403 or 429
pauses later upstream requests. Existing daily limits are three research jobs
and sixteen SEC requests; per-issuer cooldown is 30 minutes after an attempt
and six hours after a verified result. Cache size is capped at 96 MiB.

## Release state

`HIWD_PUBLIC_RESEARCH_ENABLED` is explicitly `0` in both Fly configurations and
the release resource guard rejects a release inventory with the switch enabled.
This PR does not make SEC requests, store credentials, or enable automatic
research in production. An explicit future release decision must enable the
switch and supply the PO-authorized contact in the Fly secret `SEC_USER_AGENT`.
The app refuses startup without that secret, the existing persistent volume,
and the Fly proxy trust setting. `HIWD_SEC_MAINTENANCE` remains `0`.

No live SEC result is claimed by this PR. Verification uses deterministic
offline fixtures and the existing official-source reconciliation records.
