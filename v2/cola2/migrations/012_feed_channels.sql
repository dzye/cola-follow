ALTER TABLE feeds RENAME TO single_feeds;
CREATE TABLE feeds(site TEXT NOT NULL, fingerprint TEXT NOT NULL,seen TEXT,checked INTEGER,due INTEGER,summary TEXT,PRIMARY KEY(site,fingerprint));
INSERT INTO feeds SELECT * FROM single_feeds;
DROP TABLE single_feeds;
