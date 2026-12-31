CREATE TABLE seed_sync(
 id INTEGER PRIMARY KEY CHECK(id=1), due INTEGER, checked INTEGER,
 minutes INTEGER NOT NULL, summary TEXT NOT NULL DEFAULT '', report TEXT
);
INSERT INTO seed_sync(id,minutes) VALUES(1,360);
