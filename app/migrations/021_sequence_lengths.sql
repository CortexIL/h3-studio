-- Store the actual render plan. An in-flight job must keep the same cuts
-- through upgrades, retries, retries of just the join and archive re-runs.
-- PostgreSQL names the old multi-column check according to the schema.
DO $$
DECLARE old_check name;
BEGIN
    SELECT c.conname INTO STRICT old_check FROM pg_constraint c
    JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=ANY(c.conkey)
    WHERE c.conrelid='jobs'::regclass AND c.contype='c' AND a.attname='sequence_done';
    EXECUTE format('ALTER TABLE jobs DROP CONSTRAINT %I', old_check);
END $$;
ALTER TABLE jobs
    ADD COLUMN sequence_plan smallint[],
    ADD COLUMN sequence_style text,
    ADD COLUMN sequence_scenes text[];

UPDATE jobs SET sequence_plan = CASE WHEN seconds=9 THEN ARRAY[5,5]::smallint[]
                       ELSE ARRAY[10,10,10,10,10,10,6]::smallint[] END,
                sequence_style = 'reference'
WHERE sequence_done IS NOT NULL;

ALTER TABLE jobs ADD CONSTRAINT jobs_sequence_done_check CHECK (
    (sequence_done IS NULL AND sequence_plan IS NULL AND sequence_style IS NULL AND sequence_scenes IS NULL)
    OR
    (mode='t2v' AND sequence_done IS NOT NULL AND sequence_plan IS NOT NULL
        AND sequence_style IS NOT NULL AND sequence_style IN ('extend','reference')
        AND seconds BETWEEN 1 AND 600
        AND cardinality(sequence_plan) BETWEEN 1 AND 85
        AND array_position(sequence_plan, NULL) IS NULL
        AND sequence_done BETWEEN 0 AND cardinality(sequence_plan)
        AND (sequence_scenes IS NULL OR cardinality(sequence_scenes) BETWEEN 1 AND cardinality(sequence_plan))
        AND ( (8 <= ALL(sequence_plan) AND 15 >= ALL(sequence_plan))
          OR (seconds=9 AND sequence_plan=ARRAY[5,5]::smallint[])
          OR (seconds=60 AND sequence_plan=ARRAY[10,10,10,10,10,10,6]::smallint[]) ))
);
