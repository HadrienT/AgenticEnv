from __future__ import annotations

import pytest
from corelib.db import apply_migrations, session_scope
from sqlalchemy import text

pytestmark = pytest.mark.integration

# Every kb foreign key whose first column does not lead any index on the child table.
_UNINDEXED_FOREIGN_KEYS = text(
    """
    SELECT c.conrelid::regclass::text AS child, a.attname AS column_name
    FROM pg_constraint c
    JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
    WHERE c.contype = 'f'
      AND c.connamespace = 'kb'::regnamespace
      AND NOT EXISTS (
          SELECT 1 FROM pg_index i
          WHERE i.indrelid = c.conrelid AND i.indkey[0] = c.conkey[1]
      )
    ORDER BY 1, 2
    """
)


def test_every_kb_foreign_key_is_indexed() -> None:
    # Replacing a document cascades through these keys; an unindexed one turns each
    # deleted parent row into a full scan of the child table (statement timeout on books).
    apply_migrations()
    with session_scope() as session:
        rows = session.execute(_UNINDEXED_FOREIGN_KEYS)
        unindexed = [f"{row.child}.{row.column_name}" for row in rows]
    assert unindexed == []
