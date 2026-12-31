-- A history dismissal must not release an episode claim or its retention guards.
ALTER TABLE records ADD COLUMN hidden_at INTEGER;
CREATE VIEW visible_records AS SELECT rowid AS record_seq, * FROM records WHERE hidden_at IS NULL;
