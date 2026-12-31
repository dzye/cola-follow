CREATE TABLE sites(
 id TEXT PRIMARY KEY, label TEXT NOT NULL, domain TEXT NOT NULL UNIQUE,
 adapter TEXT NOT NULL, kind TEXT NOT NULL, category INTEGER NOT NULL DEFAULT 0,
 priority INTEGER NOT NULL, enabled INTEGER NOT NULL, members INTEGER NOT NULL,
 follow INTEGER NOT NULL, revision INTEGER NOT NULL DEFAULT 1
);
INSERT INTO sites(id,label,domain,adapter,kind,priority,enabled,members,follow)
VALUES ('demo','本地片库','demo.invalid','sample','tv',10,1,1,1),
       ('backup','备用片库','backup.invalid','sample','tv',20,1,1,1);
CREATE TABLE search_results(
 digest TEXT PRIMARY KEY, owner TEXT NOT NULL REFERENCES users(id), epoch INTEGER NOT NULL,
 expires INTEGER NOT NULL, item TEXT NOT NULL
);
DELETE FROM previews;
ALTER TABLE previews ADD COLUMN item TEXT NOT NULL DEFAULT '{}';
ALTER TABLE subscriptions ADD COLUMN status TEXT NOT NULL DEFAULT 'paused';
ALTER TABLE subscriptions ADD COLUMN revision INTEGER NOT NULL DEFAULT 1;
ALTER TABLE subscriptions ADD COLUMN policy TEXT NOT NULL DEFAULT '{}';
ALTER TABLE subscriptions ADD COLUMN checked INTEGER;
ALTER TABLE subscriptions ADD COLUMN summary TEXT NOT NULL DEFAULT '';
ALTER TABLE subscriptions ADD COLUMN due INTEGER;
ALTER TABLE subscriptions ADD COLUMN title TEXT NOT NULL DEFAULT '';
ALTER TABLE records ADD COLUMN title TEXT NOT NULL DEFAULT '';
ALTER TABLE records ADD COLUMN release TEXT NOT NULL DEFAULT '';
ALTER TABLE records ADD COLUMN site TEXT NOT NULL DEFAULT '';
ALTER TABLE operations ADD COLUMN proof TEXT NOT NULL DEFAULT '{}';
ALTER TABLE operations ADD COLUMN progress REAL;
CREATE TABLE checks(
 id TEXT PRIMARY KEY, owner TEXT NOT NULL REFERENCES users(id),
 subscription TEXT NOT NULL REFERENCES subscriptions(id), created INTEGER NOT NULL,
 summary TEXT NOT NULL
);
CREATE INDEX due_checks ON subscriptions(status,due);
