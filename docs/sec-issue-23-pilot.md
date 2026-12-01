# Issue #23: single Adobe SEC pilot

This is an operator-only, one-shot validation entry point. It is not an HTTP
route, and it does not change the public research switches. The fixed run ID
and persistent ledger prevent an operator from resetting its request allowance
by restarting the process.

## Current state

Code and offline tests only. Do not run the command below until the PO has
approved the exact reviewed `main` SHA, the existing Fly machine, and this one
Adobe test. The PR itself does not authorize a deployment or live SEC request.

The command requires an interactive Fly console on the existing machine,
mounted `/data`, `HIWD_PUBLIC_RESEARCH_ENABLED=0`, and
`HIWD_SEC_MAINTENANCE=0`. It prompts for the already authorized SEC contact so
the address is not stored in source or passed in process arguments.

```sh
python -m hiwd_company.sec_pilot --execute
```

The runner dynamically resolves `ADBE` in the SEC issuer directory and uses
the shared discovery and verification pipeline. It limits the run to five
actual GET attempts and 120 seconds, admits no more than one history page, and
stops after any upstream or local failure. Each attempt is durably counted
before network I/O. It does not retry, change user agents, or fall back to
another host.

On success, the isolated report store and source cache are written below
`/data/maintenance/adbe-pilot/`. Two fresh local worker processes read back the
verified filing and compare its SHA-256 without constructing an SEC client.
The evidence summary is written to
`/data/maintenance/adbe-pilot/pilot-result.json`; the shared request ledger is
`/data/maintenance/budget.sqlite`. A failed or interrupted run remains
consumed and cannot be restarted under the same one-shot run ID.

Public research stays disabled throughout. The verified filing is not
published to the public reader by this pilot. Review the receipt, exact SEC
request count, filing identity, verification status, SHA-256, and storage
measurements before deciding whether any later product change is warranted.
