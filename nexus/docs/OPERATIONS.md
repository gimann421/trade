# NEXUS operations (v2.1)

Daily, after the NY close (scheduled): `python -m nexus growth` (ingest, G1 sleeve, fills), then
`python -m nexus meridian --snapshot <owner snapshot json>` (paper and shadow decisions), then `python -m nexus suggest` (account refresh and notes).

Rules for any run: restore `data/nexus.sqlite3` from the backup before running if it is missing; back up only if the live DB has at least as many events and
ledger accounts as the existing backup; keep dated copies. Simulated only: no broker write APIs, no live endpoints, no money movement.

What the owner must supply: a new Schwab snapshot after any real trade (share counts and cost basis); Alpaca data keys (present); Alpaca paper keys only if paper-broker routing is wanted;
a fundamentals/news feed if valuation and catalysts should stop being price proxies; an always-on host to run `python -m nexus run` (see `nexus/infra/`).
Tunable constants (all versioned in code, changes by reviewed commit): `agents/scoring.py` weights and stretch, `agents/hurdles.py` regime table and adjustment cap, `agents/funding.py` cost-per-point, tax rate and cash score.
