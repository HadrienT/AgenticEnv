-- What a document's text lacks of the source it was converted from (issue #142):
-- `kbase.schemas.ConversionIssue` objects, written at ingestion by
-- `kbase.ingestion.completeness`. NULL: never checked; `[]`: checked, nothing found.
ALTER TABLE kb.document_versions ADD COLUMN IF NOT EXISTS conversion_issues jsonb;
