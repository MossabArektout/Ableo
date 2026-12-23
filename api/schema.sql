-- Ableo's database. Safe to run again and again (IF NOT EXISTS): the API runs it at startup.

CREATE TABLE IF NOT EXISTS runs (
    id           uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    repo         text        NOT NULL,                       -- "owner/name"
    dry_run      boolean     NOT NULL DEFAULT true,          -- true = no push, no PR
    status       text        NOT NULL DEFAULT 'queued'
                 CHECK (status IN ('queued', 'running', 'done', 'failed')),
    created_at   timestamptz NOT NULL DEFAULT now(),
    started_at   timestamptz,                                -- filled by the worker (17.3)
    finished_at  timestamptz,
    cost_usd     numeric(10, 4),                             -- Claude cost of the run
    pr_url       text,
    error        text
);

-- "newest runs first" and "runs of this repo" stay fast with many rows
-- 17.6: a failed run can be resumed; attempts counts the tries
ALTER TABLE runs ADD COLUMN IF NOT EXISTS attempts integer NOT NULL DEFAULT 1;

-- 16.4: who installed the GitHub App. Rows are never deleted (old runs point to them): status says it.
CREATE TABLE IF NOT EXISTS installations (
    id           bigint      PRIMARY KEY,                    -- GitHub's installation id
    account      text        NOT NULL,                       -- the user or organization
    account_type text        NOT NULL,                       -- "User" or "Organization"
    status       text        NOT NULL DEFAULT 'active'
                 CHECK (status IN ('active', 'suspended', 'removed')),
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS installations_account_idx ON installations (lower(account));

-- the installation a run works for (NULL = none: a dry run on a public repo)
ALTER TABLE runs ADD COLUMN IF NOT EXISTS installation_id bigint REFERENCES installations(id);

CREATE INDEX IF NOT EXISTS runs_created_at_idx ON runs (created_at DESC);
CREATE INDEX IF NOT EXISTS runs_repo_idx ON runs (repo);
