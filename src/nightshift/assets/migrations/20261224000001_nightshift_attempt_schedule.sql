-- migrate:up

-- The id of the schedule that created this run's task, so a schedule can list
-- its past runs. NULL for every ordinary task and every pre-existing row.
ALTER TABLE nightshift.attempts
    ADD COLUMN IF NOT EXISTS schedule text;

-- migrate:down

ALTER TABLE nightshift.attempts DROP COLUMN IF EXISTS schedule;
