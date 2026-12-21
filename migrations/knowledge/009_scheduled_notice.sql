CREATE TABLE scheduled_notice_sent (
    notice text NOT NULL,
    period text NOT NULL,
    sent_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (notice, period)
);
