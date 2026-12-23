-- Existing Extend and R2V jobs keep their original pre-roll on resume.
-- A video opening is stored as a single PNG, just like a still opening.
ALTER TABLE jobs DROP CONSTRAINT jobs_sequence_done_check;
ALTER TABLE jobs ADD CONSTRAINT jobs_sequence_done_check CHECK (
    (sequence_done IS NULL AND sequence_plan IS NULL AND sequence_style IS NULL AND sequence_scenes IS NULL)
    OR
    (((mode='t2v' AND ref_images='[]'::jsonb)
      OR (mode='i2v' AND jsonb_array_length(ref_images)=1))
        AND sequence_done IS NOT NULL AND sequence_plan IS NOT NULL
        AND sequence_style IS NOT NULL AND sequence_style IN ('frame','extend','reference')
        AND seconds BETWEEN 1 AND 600
        AND cardinality(sequence_plan) BETWEEN 1 AND 85
        AND array_position(sequence_plan, NULL) IS NULL
        AND sequence_done BETWEEN 0 AND cardinality(sequence_plan)
        AND (sequence_scenes IS NULL OR cardinality(sequence_scenes) BETWEEN 1 AND cardinality(sequence_plan))
        AND ( (8 <= ALL(sequence_plan) AND 15 >= ALL(sequence_plan))
          OR (seconds=9 AND sequence_plan=ARRAY[5,5]::smallint[])
          OR (seconds=60 AND sequence_plan=ARRAY[10,10,10,10,10,10,6]::smallint[]) ))
);
