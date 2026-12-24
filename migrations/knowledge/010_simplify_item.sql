SET LOCAL lock_timeout = '5s';

ALTER TABLE item
    DROP CONSTRAINT item_attachment_check,
    DROP COLUMN max_idf,
    DROP COLUMN index_score,
    DROP COLUMN distilled,
    DROP COLUMN distilled_text,
    DROP COLUMN distill_state,
    DROP COLUMN distill_after,
    DROP COLUMN content_hash;

ALTER TABLE item ADD CONSTRAINT item_attachment_check CHECK (
    (type = 'file' AND parent_id IS NOT NULL AND parent_id <> id)
    OR (type <> 'file' AND parent_id IS NULL AND llm_text IS NULL)
);

DROP TABLE token_df;
