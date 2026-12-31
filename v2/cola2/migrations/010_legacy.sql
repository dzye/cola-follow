-- A migrated volume is an offline rehearsal. No transfer or scheduling authority.
CREATE TABLE legacy_import(
 id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL,
 source TEXT NOT NULL, preview TEXT NOT NULL, owner TEXT NOT NULL REFERENCES users(id),
 started INTEGER NOT NULL, finished INTEGER NOT NULL, report TEXT NOT NULL, content_digest TEXT NOT NULL
);
CREATE TABLE legacy_rows(
 source_table TEXT NOT NULL, old_key TEXT NOT NULL, target TEXT,
 evidence TEXT NOT NULL, PRIMARY KEY(source_table,old_key)
);
CREATE TABLE legacy_tasks(
 operation TEXT PRIMARY KEY REFERENCES operations(id), verdict TEXT NOT NULL,
 observed INTEGER NOT NULL, snapshot TEXT NOT NULL
);
-- Also reserve aliases of external, stopped, ambiguous and independent seed jobs.
CREATE TABLE legacy_hashes(
 hash TEXT PRIMARY KEY COLLATE NOCASE, canonical TEXT NOT NULL
);
CREATE TABLE legacy_coverage(
 work TEXT NOT NULL, season INTEGER NOT NULL, episode INTEGER NOT NULL,
 reason TEXT NOT NULL, PRIMARY KEY(work,season,episode)
);
