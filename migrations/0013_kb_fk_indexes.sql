-- Indexes on the kb foreign keys that had none. Replacing a document deletes its
-- previous version, and every ON DELETE CASCADE / SET NULL then looks up the child
-- rows by these columns: without an index, Postgres scans the whole child table once
-- per deleted parent row. On 2026-12-09 re-ingesting a 2121-chunk book scanned the
-- ~97k equations once per chunk and hit the statement timeout.
CREATE INDEX IF NOT EXISTS ix_equations_chunk_id ON kb.equations (chunk_id);
CREATE INDEX IF NOT EXISTS ix_equations_document_version_id ON kb.equations (document_version_id);
CREATE INDEX IF NOT EXISTS ix_tables_chunk_id ON kb.tables (chunk_id);
CREATE INDEX IF NOT EXISTS ix_sections_parent_id ON kb.sections (parent_id);
CREATE INDEX IF NOT EXISTS ix_chunks_section_id ON kb.chunks (section_id);
CREATE INDEX IF NOT EXISTS ix_document_versions_ingestion_run_id ON kb.document_versions (ingestion_run_id);
