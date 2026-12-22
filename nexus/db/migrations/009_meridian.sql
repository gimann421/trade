-- MERIDIAN decision journal (v2.1). One immutable record per full run; scores for every subject considered; paralysis audits.
CREATE TABLE meridian_runs (
    run_id        TEXT PRIMARY KEY,
    account_id    TEXT NOT NULL REFERENCES ledger_accounts(account_id),
    run_at        TEXT NOT NULL,
    regime        TEXT NOT NULL,
    hurdle        REAL NOT NULL,
    decision_type TEXT NOT NULL,
    label         TEXT NOT NULL,
    record_json   TEXT NOT NULL,
    record_sha256 TEXT NOT NULL,
    event_id      TEXT NOT NULL
);
CREATE TABLE meridian_scores (
    run_id     TEXT NOT NULL REFERENCES meridian_runs(run_id),
    subject    TEXT NOT NULL,
    kind       TEXT NOT NULL CHECK (kind IN ('HOLDING','OPPORTUNITY','RESERVE_CASH')),
    score      REAL NOT NULL,
    confidence REAL NOT NULL,
    edge       REAL,
    detail_json TEXT NOT NULL,
    PRIMARY KEY (run_id, subject, kind)
);
CREATE TABLE paralysis_audits (
    audit_id      TEXT PRIMARY KEY,
    account_id    TEXT NOT NULL,
    at            TEXT NOT NULL,
    stats_json    TEXT NOT NULL,
    findings_json TEXT NOT NULL
);
CREATE TRIGGER meridian_runs_no_update BEFORE UPDATE ON meridian_runs BEGIN SELECT RAISE(ABORT, 'meridian runs are immutable'); END;
CREATE TRIGGER meridian_runs_no_delete BEFORE DELETE ON meridian_runs BEGIN SELECT RAISE(ABORT, 'meridian runs are immutable'); END;
CREATE TRIGGER meridian_scores_no_update BEFORE UPDATE ON meridian_scores BEGIN SELECT RAISE(ABORT, 'scores are immutable'); END;
CREATE TRIGGER meridian_scores_no_delete BEFORE DELETE ON meridian_scores BEGIN SELECT RAISE(ABORT, 'scores are immutable'); END;
CREATE TRIGGER paralysis_audits_no_update BEFORE UPDATE ON paralysis_audits BEGIN SELECT RAISE(ABORT, 'audits are immutable'); END;
CREATE TRIGGER paralysis_audits_no_delete BEFORE DELETE ON paralysis_audits BEGIN SELECT RAISE(ABORT, 'audits are immutable'); END;
