-- Existing sites keep single-release behaviour until an administrator opts in.
ALTER TABLE sites ADD COLUMN packs TEXT NOT NULL DEFAULT 'off';
ALTER TABLE sites ADD COLUMN handoff INTEGER NOT NULL DEFAULT 0;
UPDATE sites SET packs='partial' WHERE adapter='sample';
ALTER TABLE operations ADD COLUMN phase TEXT NOT NULL DEFAULT 'active';
ALTER TABLE operations ADD COLUMN note TEXT NOT NULL DEFAULT '';
ALTER TABLE operations ADD COLUMN checked INTEGER;
ALTER TABLE operations ADD COLUMN since INTEGER;
ALTER TABLE operations ADD COLUMN last_sample INTEGER;
ALTER TABLE operations ADD COLUMN hits INTEGER NOT NULL DEFAULT 0;
ALTER TABLE operations ADD COLUMN sampled_plan TEXT;
ALTER TABLE operations ADD COLUMN transferred INTEGER NOT NULL DEFAULT 0;
ALTER TABLE records ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0;
CREATE INDEX operation_owners ON records(operation,owner);
CREATE TABLE parts(
 operation TEXT NOT NULL REFERENCES operations(id),episode INTEGER NOT NULL,
 file_index INTEGER, bytes INTEGER NOT NULL,progress REAL,
 PRIMARY KEY(operation,episode), UNIQUE(operation,file_index)
);
CREATE TABLE protection(
 id INTEGER PRIMARY KEY CHECK(id=1),revision INTEGER NOT NULL,minimum INTEGER NOT NULL,
 minutes INTEGER NOT NULL,observations INTEGER NOT NULL,limit_count INTEGER NOT NULL,cooldown INTEGER NOT NULL
);
INSERT INTO protection VALUES(1,1,3,60,3,2,6);
CREATE TABLE switches(
 previous TEXT NOT NULL REFERENCES operations(id),candidate TEXT PRIMARY KEY REFERENCES operations(id),
 created INTEGER NOT NULL,finished INTEGER,state TEXT NOT NULL
);
CREATE INDEX switch_history ON switches(previous);
DELETE FROM previews;
DELETE FROM search_results;
