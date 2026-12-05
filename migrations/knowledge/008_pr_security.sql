CREATE TABLE pr_security_spend (
    period date PRIMARY KEY,
    nanodollars bigint NOT NULL CHECK (nanodollars >= 0)
);

CREATE TABLE pr_security_call (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    period date NOT NULL REFERENCES pr_security_spend,
    reserved bigint NOT NULL,
    billed bigint,
    created_at timestamptz NOT NULL DEFAULT now(),
    input_tokens integer,
    cached_tokens integer,
    cache_write_tokens integer,
    output_tokens integer,
    flex boolean
);

CREATE TABLE pr_security_job (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    repository text NOT NULL,
    pr integer NOT NULL,
    comment_id bigint,
    command text NOT NULL CHECK (command IN ('review', 'deploy')),
    base_sha text NOT NULL,
    head_sha text NOT NULL,
    installation bigint NOT NULL,
    base_ref text,
    check_id bigint UNIQUE,
    active boolean NOT NULL DEFAULT true,
    dirty boolean NOT NULL DEFAULT true,
    next_run timestamptz NOT NULL DEFAULT now(),
    generation bigint NOT NULL DEFAULT 0,
    attempts integer NOT NULL DEFAULT 0,
    UNIQUE (repository, comment_id),
    CHECK (command <> 'deploy' OR comment_id IS NOT NULL)
);

CREATE INDEX pr_security_pending ON pr_security_job (next_run) WHERE dirty AND active;
CREATE INDEX pr_security_reviews ON pr_security_job (repository, pr, head_sha) WHERE active;

CREATE TABLE pr_security_prompt (
    repository text NOT NULL,
    pr integer NOT NULL,
    head_sha text NOT NULL,
    base_ref text NOT NULL,
    installation bigint NOT NULL,
    check_id bigint UNIQUE NOT NULL,
    PRIMARY KEY (repository, pr)
);
