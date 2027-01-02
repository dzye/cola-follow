-- Verified legacy connector scopes, independent of user settings and episode progress.
CREATE TABLE follow_bindings (
    original TEXT NOT NULL,
    scope TEXT NOT NULL,
    binding TEXT NOT NULL,
    PRIMARY KEY (original, scope)
);
