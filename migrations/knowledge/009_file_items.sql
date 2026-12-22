ALTER TABLE item
    ADD COLUMN type text,
    ADD COLUMN parent_id bigint,
    ADD COLUMN llm_text text;

UPDATE item i
SET type = CASE d.source
    WHEN 'slack' THEN 'slack_thread'
    WHEN 'notion' THEN 'notion_page'
    ELSE d.source END,
    metadata = CASE WHEN d.source = 'notion'
        OR (d.source = 'slack' AND i.raw @? '$[*].files[*]')
        THEN i.metadata || '{"file_state":"discover"}'::jsonb ELSE i.metadata END
FROM data_source d WHERE i.data_source_id = d.id;

ALTER TABLE item
    ALTER COLUMN type SET NOT NULL,
    ADD CONSTRAINT item_source_identity UNIQUE (data_source_id, id),
    ADD CONSTRAINT item_parent FOREIGN KEY (data_source_id, parent_id)
        REFERENCES item (data_source_id, id) ON DELETE CASCADE,
    ADD CONSTRAINT item_attachment_check CHECK (
        (type = 'file' AND parent_id IS NOT NULL AND parent_id <> id AND distill_state = 'skipped')
        OR (type <> 'file' AND parent_id IS NULL AND llm_text IS NULL)
    );

CREATE INDEX item_parent_idx ON item (parent_id) WHERE parent_id IS NOT NULL;
CREATE INDEX item_file_queue ON item ((metadata->>'file_state' = 'discover'), indexed_at, id)
    WHERE metadata->>'file_state' IN ('discover','extract','luna');
CREATE INDEX item_title_lower_bigm ON item USING gin (lower(title) gin_bigm_ops);
CREATE INDEX item_llm_lower_bigm ON item USING gin (lower(llm_text) gin_bigm_ops)
    WHERE llm_text IS NOT NULL;
