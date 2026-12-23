-- One serialized repair per chain. Completed alternatives point to private
-- objects; the original checkpoints remain available until final assembly.
ALTER TABLE jobs ADD COLUMN sequence_repair jsonb,
    ADD COLUMN sequence_fixes jsonb NOT NULL DEFAULT '{}'::jsonb,
    ADD CONSTRAINT jobs_repair_check CHECK
        (sequence_repair IS NULL OR
         (sequence_done IS NOT NULL AND sequence_repair->>'state'
          IN ('pending', 'running', 'applied', 'failed')));
