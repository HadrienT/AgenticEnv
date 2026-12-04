-- The text of each section, written at ingestion (`kb.get_section`, issue #92): the
-- section's own blocks in reading order (prose, `$$ display equations $$`, tables),
-- without its heading and without its subsections. Chunks cannot give it back exactly:
-- they overlap, and the section chunker merges short sibling sections into one chunk.
-- NULL: the version was ingested before this column existed, see
-- `kbase backfill-sections`; an empty string is a section with no text of its own.
ALTER TABLE kb.sections ADD COLUMN IF NOT EXISTS content text;
