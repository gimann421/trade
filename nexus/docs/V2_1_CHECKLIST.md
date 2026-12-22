# NEXUS AIS v2.0 + v2.1: implemented / partial / planned

Status as of 2026-12-22 (updated after PRs 146-149). v2.1 wins wherever it modifies v2.0. "Tested" means covered by the repo's CI tests.

## Implemented and tested
- Modular monolith in `nexus/`, SQLite, immutable hash-chained event log, governance lock, anti-backdating (decision events stamped before outcomes).
- Three separate ledgers (ACTUAL / SHADOW / PAPER_SLEEVE) with DB triggers blocking cross-ledger entries; owner snapshots (immutable), shadow opened from a snapshot, reconciliation.
- Data foundation: calendars, bars with lineage, quality checks, point-in-time reads, fail-closed decision data gate.
- Execution simulator (next-open fills, slippage, half-spread, volume cap, expiry) and order lifecycle; deterministic risk gate; paper-only Alpaca adapter (needs keys, unused).
- Hypothesis registry, backtest engine, single-use holdout, Q0-Q7 promotion ladder, Red Team (deterministic), call gate.
- Scheduler, health, halt/resume, Dockerfile; static dashboard; owner recommendations (concentration, tax-loss, stale snapshot); judgment-call track; G1 forward-test sleeve; daily search loop (46 ETF candidates, none cleared).

## Implemented and tested since the first checklist (nexus/agents/, 13 tests in tests/nexus/test_meridian.py)
- Six agents with structured views; 0-10 score (9 versioned dimensions, confidence, drivers); regime hurdle table with capped, explained adjustments.
- Funding-source comparison (reserve cash, a named holding, or a planned sale) after estimated tax and friction; minimum edge 1.0 point.
- Explicit decision every run (8 types), no-trade records (best candidate, score, funding score, hurdle, reason, trigger), immutable journal, opportunity leaderboard, since-decision outcomes vs VTI, paralysis audit (never forces a trade).
- Execution on two simulated ledgers: "MERIDIAN paper" ($100k) and "MERIDIAN shadow" (copy of the owner's portfolio; VTI, VXUS, RSP are never sold or used as funding). Hard vetoes limited to the six v2.1 items; data-blocked runs are journaled and superseded.
- Learning loop: score and per-dimension rank correlation with forward returns; proposals only, never applied automatically (needs 150 scored outcomes).
- Dashboard section for decisions, leaderboard, journal, paralysis audit and learning status.
- End-to-end test: decide, paper-execute, fill, monitor next day, journal, accounting and audit chain verified.

## Still partial or planned
- HEDGE (shorts and derivatives barred at launch; only raising cash or rotating to defensive ETFs is possible, not yet a distinct decision type in the code).
- Independent Red Team and validation committee for systematic strategies (automated Red Team only).
- Fundamentals, news and earnings feeds (price-derived proxies today), multi-asset breadth beyond equities and ETFs, always-on deployment, Schwab API, Alpaca paper keys.
- Shadow M9 validation period (needs weeks of forward data before any judgement of the score).

## Known data gaps (stated, not hidden)
- No fundamentals, news or earnings feed: ATLAS and HORIZON will use price-derived proxies with reduced confidence until a feed is supplied.
- HEDGE: shorts and derivatives are barred at launch, so hedging would only be raising cash or rotating into defensive ETFs; derivative hedges stay planned.
- No real-broker, Schwab API or Alpaca paper connection (owner must supply keys or OAuth); real orders remain impossible by design.
- Tax lots and holding periods unknown; tax estimates use an assumed rate and are flagged as assumptions.
