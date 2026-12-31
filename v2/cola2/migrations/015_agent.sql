CREATE TABLE agent_keys(
 id TEXT PRIMARY KEY, owner TEXT NOT NULL REFERENCES users(id), epoch INTEGER NOT NULL,
 name TEXT NOT NULL, site TEXT NOT NULL, site_revision INTEGER NOT NULL,
 writable INTEGER NOT NULL, digest TEXT NOT NULL UNIQUE,
 created INTEGER NOT NULL, expires INTEGER NOT NULL, used INTEGER, revoked INTEGER
);
CREATE INDEX agent_owner ON agent_keys(owner,created);
CREATE TABLE agent_events(
 id INTEGER PRIMARY KEY, key TEXT NOT NULL REFERENCES agent_keys(id),
 action TEXT NOT NULL, outcome TEXT NOT NULL, at INTEGER NOT NULL
);
CREATE INDEX agent_event_key ON agent_events(key,id);
CREATE TABLE agent_hits(
 id TEXT PRIMARY KEY, key TEXT NOT NULL REFERENCES agent_keys(id), expires INTEGER NOT NULL,
 payload TEXT NOT NULL
);
CREATE INDEX agent_expiry ON agent_hits(expires);
CREATE TABLE agent_refs(
 id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL, kind TEXT NOT NULL,
 ref TEXT NOT NULL, revision INTEGER NOT NULL, UNIQUE(owner,kind,ref,revision)
);
