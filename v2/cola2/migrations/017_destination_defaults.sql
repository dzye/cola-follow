-- Missing rule = infer from visible presets. NULL = keep the downloader root.
CREATE TABLE destination_defaults(
    kind TEXT PRIMARY KEY NOT NULL,
    destination TEXT REFERENCES destinations(id) ON DELETE SET NULL
);
