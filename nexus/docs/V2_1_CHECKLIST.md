# NEXUS AIS v2.0 + v2.1: implemented / partial / planned

Status as of 2026-12-21. v2.1 wins wherever it modifies v2.0. "Tested" means covered by the repo's CI tests.

## Implemented and tested
- Modular monolith in `nexus/`, SQLite, immutable hash-chained event log, governance lock, anti-backdating (decision events stamped before outcomes).
- Three separate ledgers (ACTUAL / SHADOW / PAPER_SLEEVE) with DB triggers blocking cross-ledger entries; owner snapshots (immutable), shadow opened from a snapshot, reconciliation.
- Data foundation: calendars, bars with lineage, quality checks, point-in-time reads, fail-closed decision data gate.
- Execution simulator (next-open fills, slippage, half-spread, volume cap, expiry) and order lifecycle; deterministic risk gate; paper-only Alpaca adapter (needs keys, unused).
- Hypothesis registry, backtest engine, single-use holdout, Q0-Q7 promotion ladder, Red Team (deterministic), call gate.
- Scheduler, health, halt/resume, Dockerfile; static dashboard; owner recommendations (concentration, tax-loss, stale snapshot); judgment-call track; G1 forward-test sleeve; daily search loop (46 ETF candidates, none cleared).

## Partial
- Six agents: roles exist only as labels in earlier code. No PRISM / ATLAS / ORION / SENTINEL / HORIZON / MERIDIAN modules yet.
- Scoring: judgment gate and G1 rank exist, but not the 0-10 multi-dimension score with confidence and drivers.
- Red Team: automated code, not an independent reviewer.
- Dashboard: has ledgers, orders, research tiers; lacks decision journal, opportunity leaderboard, paralysis audit, risk center.
- Shadow account: needs re-creating from the Dec 15 snapshot (lost in the Dec 7 DB incident).
- Deployment: Dockerfile exists, nothing deployed (needs an always-on host).

## Planned (v2.1 core, being built next in `nexus/agents/`)
1. Six-agent layer with structured views (vote, confidence, evidence, counterargument, uncertainty, what would change the view).
2. 0-10 score with the v2.1 dimensions, versioned weights, confidence and key drivers; scores for holdings, reserve cash, maintain-allocation and new opportunities.
3. Dynamic hurdles: regime reference table (Panic 7.4 ... Euphoric 9.3), bounded explained adjustments, no mechanical stacking.
4. Funding-source comparison with tax and friction estimates; incremental edge versus the exact source.
5. Explicit decision every run (BUY/ADD, SELL/REDUCE, ROTATE, REBALANCE, HEDGE, HOLD, WAIT FOR TRIGGER, NO ACTION with reason) as an immutable record; no-trade records the best candidate, score, hurdle, why it failed, and trigger.
6. Hard vetoes limited to the six v2.1 constraints; MERIDIAN decisions executed in shadow and paper without Q0-Q7.
7. Decision journal, opportunity leaderboard, paralysis audit (never forces trades), outcome scoring versus VTI.
8. Learning loop: calibration of score versus realised result, agent track record.
9. Dashboard sections and an end-to-end decision-cycle test; deployment and operations docs.

## Known data gaps (stated, not hidden)
- No fundamentals, news or earnings feed: ATLAS and HORIZON will use price-derived proxies with reduced confidence until a feed is supplied.
- HEDGE: shorts and derivatives are barred at launch, so hedging would only be raising cash or rotating into defensive ETFs; derivative hedges stay planned.
- No real-broker, Schwab API or Alpaca paper connection (owner must supply keys or OAuth); real orders remain impossible by design.
- Tax lots and holding periods unknown; tax estimates use an assumed rate and are flagged as assumptions.
