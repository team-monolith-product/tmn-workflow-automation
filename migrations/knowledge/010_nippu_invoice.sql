CREATE TABLE IF NOT EXISTS nippu_invoice (
    channel_id          TEXT NOT NULL,
    thread_ts           TEXT NOT NULL,
    status              TEXT NOT NULL CHECK (
        status IN ('pending', 'cancelled', 'issuing', 'unknown', 'accepted', 'done')
    ),
    invoice             JSONB NOT NULL,
    revision            INTEGER NOT NULL DEFAULT 1,
    preview_ts          TEXT,
    live                BOOLEAN,
    client_reference_id TEXT UNIQUE,
    issuance_key        TEXT UNIQUE,
    nts_transaction_id  TEXT,
    issue_date          DATE,
    identification_number TEXT NOT NULL,
    total               BIGINT NOT NULL,
    notified            BOOLEAN NOT NULL DEFAULT FALSE,
    ledger_tried        BOOLEAN NOT NULL DEFAULT FALSE,
    pdf_state           TEXT NOT NULL DEFAULT 'waiting' CHECK (
        pdf_state IN ('waiting', 'uploading', 'posted', 'failed', 'gave_up')
    ),
    warned              BOOLEAN NOT NULL DEFAULT FALSE,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    accepted_at         TIMESTAMPTZ,
    PRIMARY KEY (channel_id, thread_ts)
);

CREATE INDEX IF NOT EXISTS nippu_invoice_duplicate_idx
    ON nippu_invoice (identification_number, total, accepted_at);
