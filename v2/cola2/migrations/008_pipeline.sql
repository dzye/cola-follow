-- A shared file is imported once, irrespective of how many accounts follow it.
CREATE TABLE import_jobs(
 id TEXT PRIMARY KEY, operation TEXT NOT NULL, episode INTEGER NOT NULL,
 binding TEXT NOT NULL, stage TEXT NOT NULL, due INTEGER, attempts INTEGER NOT NULL DEFAULT 0,
 revision INTEGER NOT NULL DEFAULT 1, updated INTEGER NOT NULL, summary TEXT NOT NULL,
 stamp TEXT, metadata TEXT, subtitle BLOB, format TEXT, caption TEXT,
 manifest TEXT, receipt TEXT, UNIQUE(operation,episode)
);
CREATE INDEX import_due ON import_jobs(due);
CREATE TABLE import_baseline(operation TEXT NOT NULL, episode INTEGER NOT NULL, PRIMARY KEY(operation,episode));
