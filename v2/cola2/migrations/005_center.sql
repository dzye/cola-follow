ALTER TABLE operations ADD COLUMN transfer TEXT;
ALTER TABLE records ADD COLUMN reused INTEGER;
ALTER TABLE checks ADD COLUMN started INTEGER;
ALTER TABLE checks ADD COLUMN trigger_kind TEXT;
ALTER TABLE checks ADD COLUMN outcome TEXT;
ALTER TABLE checks ADD COLUMN conditions TEXT;
CREATE INDEX personal_checks ON checks(owner,created);
CREATE INDEX sync_order ON operations(client,phase,checked);
CREATE TABLE receiver_cache(
 id INTEGER PRIMARY KEY CHECK(id=1), checked INTEGER, payload TEXT, unavailable INTEGER NOT NULL
);
CREATE TABLE task_policy(
 id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL, detail INTEGER NOT NULL, daily INTEGER NOT NULL
);
INSERT INTO task_policy VALUES(1,1,90,365);
CREATE TABLE transfer_log(
 operation TEXT NOT NULL REFERENCES operations(id), at INTEGER NOT NULL,
 transfer TEXT NOT NULL, progress REAL
);
CREATE INDEX transfer_history ON transfer_log(operation,at);
