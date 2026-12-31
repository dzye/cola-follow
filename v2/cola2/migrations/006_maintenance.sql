CREATE TABLE maintenance_runs(
 id TEXT PRIMARY KEY,owner TEXT REFERENCES users(id),kind TEXT NOT NULL,object TEXT NOT NULL,
 title TEXT NOT NULL,site TEXT,trigger TEXT NOT NULL,started INTEGER NOT NULL,ended INTEGER,
 status TEXT NOT NULL,summary TEXT NOT NULL,conditions TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX by_actor ON maintenance_runs(owner,started);
CREATE TABLE watches(
 id TEXT PRIMARY KEY,owner TEXT NOT NULL REFERENCES users(id),signature TEXT NOT NULL,
 spec TEXT NOT NULL,enabled INTEGER NOT NULL DEFAULT 1,revision INTEGER NOT NULL DEFAULT 1,
 due INTEGER,queued TEXT,checked INTEGER,summary TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX distinct_watch ON watches(owner,signature);
CREATE TABLE feeds(site TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,seen TEXT,checked INTEGER,due INTEGER,summary TEXT);
CREATE TABLE refill(
 id INTEGER PRIMARY KEY CHECK(id=1),revision INTEGER NOT NULL DEFAULT 1,policy TEXT NOT NULL DEFAULT '{}',
 observed TEXT NOT NULL DEFAULT '{}',due INTEGER,checked INTEGER,summary TEXT NOT NULL DEFAULT ''
);
INSERT INTO refill(id) VALUES(1);
CREATE TABLE seeds(
 id TEXT PRIMARY KEY,client TEXT NOT NULL,hash TEXT NOT NULL,site TEXT NOT NULL,proof TEXT NOT NULL,
 created INTEGER NOT NULL,state TEXT NOT NULL,completed INTEGER,note TEXT NOT NULL DEFAULT '',
 UNIQUE(client,hash)
);
CREATE TABLE cleanup_rules(
 sub TEXT PRIMARY KEY REFERENCES subscriptions(id), revision INTEGER NOT NULL,days INTEGER NOT NULL,
 latest INTEGER NOT NULL,hours INTEGER NOT NULL,cutoff INTEGER NOT NULL,due INTEGER,checked INTEGER,summary TEXT NOT NULL DEFAULT ''
);
ALTER TABLE records ADD COLUMN extended INTEGER;
ALTER TABLE records ADD COLUMN cleaned INTEGER;
ALTER TABLE operations ADD COLUMN completed INTEGER;
CREATE TABLE removals(
 id TEXT PRIMARY KEY, target TEXT NOT NULL,record TEXT,created INTEGER NOT NULL,checked INTEGER,
 state TEXT NOT NULL,snapshot TEXT NOT NULL,run TEXT NOT NULL REFERENCES maintenance_runs(id)
);
CREATE UNIQUE INDEX once_only ON removals(target) WHERE state='pending';
