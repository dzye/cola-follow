-- NULL inherits the adapter defaults. An empty list hides only manual search.
ALTER TABLE sites ADD COLUMN search_kinds TEXT;
