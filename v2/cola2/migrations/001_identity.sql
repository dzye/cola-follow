CREATE TABLE users(
 id TEXT PRIMARY KEY, username TEXT COLLATE NOCASE NOT NULL UNIQUE,
 display TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('admin','member')),
 status TEXT NOT NULL CHECK(status IN ('pending','active','disabled','deleted')),
 password TEXT, epoch INTEGER NOT NULL DEFAULT 1, revision INTEGER NOT NULL DEFAULT 1,
 created INTEGER NOT NULL, last_login INTEGER,
 CHECK(status!='active' OR password IS NOT NULL)
);
CREATE TABLE sessions(
 digest TEXT PRIMARY KEY, owner TEXT NOT NULL REFERENCES users(id), epoch INTEGER NOT NULL,
 expires INTEGER NOT NULL, seen INTEGER NOT NULL, idle INTEGER NOT NULL
);
CREATE INDEX user_sessions ON sessions(owner);
CREATE TABLE grants(
 digest TEXT PRIMARY KEY, owner TEXT NOT NULL UNIQUE REFERENCES users(id),
 purpose TEXT NOT NULL CHECK(purpose IN ('activate','reset')), expires INTEGER NOT NULL
);
CREATE TABLE audit(
 id INTEGER PRIMARY KEY, actor TEXT NOT NULL REFERENCES users(id), target TEXT NOT NULL REFERENCES users(id),
 action TEXT NOT NULL, at INTEGER NOT NULL, request_id TEXT NOT NULL
);
CREATE TABLE throttles(
 scope TEXT PRIMARY KEY, attempts INTEGER NOT NULL, until INTEGER NOT NULL
);
