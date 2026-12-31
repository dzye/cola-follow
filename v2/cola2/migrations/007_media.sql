CREATE TABLE media_plans(
 scope TEXT NOT NULL, kind TEXT NOT NULL,title TEXT NOT NULL,revision INTEGER NOT NULL,
 policy TEXT NOT NULL,enabled INTEGER NOT NULL,minutes INTEGER NOT NULL,since INTEGER NOT NULL,
 due INTEGER, checked INTEGER,summary TEXT NOT NULL DEFAULT '',binding TEXT NOT NULL,
 PRIMARY KEY(scope,kind)
);
CREATE TABLE media_queue(
 id TEXT PRIMARY KEY,scope TEXT NOT NULL, kind TEXT NOT NULL, revision INTEGER NOT NULL,
 object TEXT NOT NULL, action TEXT NOT NULL, payload TEXT NOT NULL, due INTEGER NOT NULL,
 attempts INTEGER NOT NULL DEFAULT 0, started TEXT, UNIQUE(scope,kind,object)
);
CREATE INDEX media_due ON media_queue(kind,due);
CREATE TABLE media_detail(run TEXT PRIMARY KEY,detail TEXT NOT NULL);
CREATE TABLE media_previews(id TEXT PRIMARY KEY,owner TEXT NOT NULL,expires INTEGER NOT NULL,body TEXT NOT NULL);
CREATE TABLE fnos(id INTEGER PRIMARY KEY CHECK(id=1),session TEXT NOT NULL);
CREATE TABLE metadata_links(owner TEXT NOT NULL,object TEXT NOT NULL,current TEXT,previous TEXT,revision INTEGER NOT NULL,PRIMARY KEY(owner,object));
CREATE TABLE subtitle_search_cache(key TEXT PRIMARY KEY,expires REAL,payload TEXT);
CREATE TABLE external_videos(owner TEXT NOT NULL,id TEXT PRIMARY KEY,title TEXT NOT NULL,season INTEGER NOT NULL,episode INTEGER NOT NULL,release TEXT NOT NULL,proof TEXT NOT NULL,created INTEGER NOT NULL);
CREATE TABLE subtitle_tasks(owner TEXT NOT NULL,record TEXT PRIMARY KEY,state TEXT NOT NULL,summary TEXT NOT NULL,checked INTEGER NOT NULL,
 stamp TEXT,filename TEXT,checksum TEXT);
CREATE TABLE subtitle_choices(id TEXT PRIMARY KEY,owner TEXT NOT NULL,record TEXT NOT NULL,stamp TEXT NOT NULL,meta TEXT NOT NULL,body BLOB NOT NULL,expires INTEGER NOT NULL);
CREATE INDEX subtitle_by_record ON subtitle_choices(owner,record);
CREATE TABLE site_health(site TEXT PRIMARY KEY,revision INTEGER NOT NULL,failures INTEGER NOT NULL);
CREATE TABLE media_seen(scope TEXT NOT NULL,kind TEXT NOT NULL,event TEXT NOT NULL,at INTEGER NOT NULL,PRIMARY KEY(scope,kind,event));
ALTER TABLE records ADD COLUMN movie_notify INTEGER NOT NULL DEFAULT 0;
ALTER TABLE operations ADD COLUMN idle_from INTEGER;
ALTER TABLE operations ADD COLUMN lost_count INTEGER NOT NULL DEFAULT 0;

