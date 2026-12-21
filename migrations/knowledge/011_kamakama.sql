CREATE TABLE kamakama_proposal (
    channel_id text NOT NULL,
    thread_ts text NOT NULL,
    spreadsheet_id text NOT NULL,
    cell text NOT NULL,
    from_value text NOT NULL,
    to_value text NOT NULL,
    why text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (channel_id, thread_ts, spreadsheet_id, cell)
);

CREATE TABLE kamakama_upload (
    slack_file_id text PRIMARY KEY,
    drive_file_id text,
    folder_id text NOT NULL,
    name text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
