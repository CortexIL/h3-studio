-- NULL for ordinary clips. Each successful render advances one durable checkpoint.
ALTER TABLE jobs ADD COLUMN sequence_done smallint
    CHECK (sequence_done IS NULL OR
           (mode = 't2v' AND ((seconds = 60 AND sequence_done BETWEEN 0 AND 7)
                            OR (seconds = 9 AND sequence_done BETWEEN 0 AND 2))));
