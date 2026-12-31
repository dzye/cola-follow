CREATE TABLE subscriptions(
 id TEXT PRIMARY KEY, owner TEXT NOT NULL REFERENCES users(id), work TEXT NOT NULL,
 season INTEGER NOT NULL, start INTEGER NOT NULL, created INTEGER NOT NULL,
 UNIQUE(owner,work,season)
);
CREATE TABLE operations(
 id TEXT PRIMARY KEY, client TEXT NOT NULL, hash TEXT NOT NULL, file_index INTEGER NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('queued','unknown','accepted')),
 UNIQUE(client,hash)
);
CREATE TABLE claims(
 work TEXT NOT NULL, season INTEGER NOT NULL, episode INTEGER NOT NULL,
 operation TEXT NOT NULL REFERENCES operations(id),
 PRIMARY KEY(work,season,episode)
);
CREATE TABLE records(
 id TEXT PRIMARY KEY, owner TEXT NOT NULL REFERENCES users(id), operation TEXT NOT NULL REFERENCES operations(id),
 kind TEXT NOT NULL, work TEXT NOT NULL, season INTEGER NOT NULL, episode INTEGER NOT NULL,
 created INTEGER NOT NULL, request_key TEXT NOT NULL, payload TEXT NOT NULL,
 UNIQUE(owner,kind,request_key)
);
CREATE INDEX personal_records ON records(owner,created DESC,id DESC);
CREATE TABLE previews(
 digest TEXT PRIMARY KEY, owner TEXT NOT NULL REFERENCES users(id), epoch INTEGER NOT NULL,
 work TEXT NOT NULL, expires INTEGER NOT NULL
);
