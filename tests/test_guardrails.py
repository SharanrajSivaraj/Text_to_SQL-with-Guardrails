"""Offline tests for the SQLite role guardrails and the SQL clean-up helper.

These tests never call Ollama. Each test opens a fresh temporary copy of the
bundled Chinook database, installs a role with ``apply_role_guardrails`` and
runs hand-written SQL, the same way Stage 3 runs model-generated SQL.

Run from the project root:

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

# Make the project-root modules importable when tests run from any folder.
PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from guardrails import (  # noqa: E402
    VALID_ROLES,
    apply_role_guardrails,
    execute_guarded,
    is_authorization_error,
)
from text_to_sql import SOURCE_DATABASE, clean_generated_sql, describe_schema  # noqa: E402

TRACK_COUNT = 3503  # Rows in Chinook's Track table.


class GuardrailTestCase(unittest.TestCase):
    """Give every test its own disposable Chinook copy."""

    def setUp(self) -> None:
        self._temp_dir = tempfile.TemporaryDirectory(prefix="text-to-sql-test-")
        self.database_path = Path(self._temp_dir.name) / "chinook.sqlite"
        shutil.copy2(SOURCE_DATABASE, self.database_path)

    def tearDown(self) -> None:
        self._temp_dir.cleanup()

    def connect(self, role: str | None) -> sqlite3.Connection:
        """Open the copy, optionally with a role's authorizer installed."""
        connection = sqlite3.connect(self.database_path)
        self.addCleanup(connection.close)
        if role is not None:
            apply_role_guardrails(connection, role)
        return connection

    def assertBlocked(self, connection: sqlite3.Connection, sql: str) -> None:
        """SQLite must refuse to prepare the statement for this role."""
        with self.assertRaises(sqlite3.DatabaseError) as caught:
            connection.execute(sql)
        self.assertTrue(
            is_authorization_error(caught.exception),
            f"expected an authorization error, got: {caught.exception}",
        )

    def track_count(self) -> int:
        """Count tracks with an unguarded connection (the ground truth)."""
        connection = self.connect(None)
        return connection.execute("SELECT COUNT(*) FROM Track").fetchone()[0]


class AnalystRoleTests(GuardrailTestCase):
    def test_reads_catalog_tables_and_joins(self) -> None:
        connection = self.connect("analyst")
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM Track").fetchone()[0], TRACK_COUNT)
        rows = connection.execute(
            "SELECT Artist.Name, COUNT(*) FROM Album JOIN Artist USING (ArtistId) "
            "GROUP BY Artist.Name ORDER BY 2 DESC LIMIT 3"
        ).fetchall()
        self.assertEqual(len(rows), 3)

    def test_write_is_blocked_and_data_is_unchanged(self) -> None:
        connection = self.connect("analyst")
        self.assertBlocked(connection, "DELETE FROM Track")
        self.assertBlocked(connection, "UPDATE Track SET Name = 'x'")
        self.assertBlocked(connection, "DROP TABLE Track")
        self.assertBlocked(connection, "CREATE TABLE Notes (Id INTEGER)")
        self.assertEqual(self.track_count(), TRACK_COUNT)

    def test_billing_tables_are_blocked(self) -> None:
        connection = self.connect("analyst")
        self.assertBlocked(connection, "SELECT * FROM Customer")
        self.assertBlocked(connection, "SELECT SUM(Total) FROM Invoice")

    def test_catalog_join_to_billing_table_is_blocked(self) -> None:
        connection = self.connect("analyst")
        self.assertBlocked(
            connection,
            "SELECT Track.Name FROM Track JOIN InvoiceLine "
            "ON Track.TrackId = InvoiceLine.TrackId LIMIT 1",
        )

    def test_schema_table_is_blocked(self) -> None:
        connection = self.connect("analyst")
        self.assertBlocked(connection, "SELECT sql FROM sqlite_master")


class JoinBypassTests(GuardrailTestCase):
    """USING / NATURAL joins slip past the authorizer; execute_guarded stops them."""

    USING_JOIN = "SELECT COUNT(*) FROM Track JOIN InvoiceLine USING (TrackId)"
    NATURAL_JOIN = "SELECT Track.Name FROM Track NATURAL JOIN InvoiceLine LIMIT 1"

    def assertGuardedBlocked(self, connection: sqlite3.Connection, sql: str, role: str) -> None:
        with self.assertRaises(sqlite3.DatabaseError) as caught:
            execute_guarded(connection, sql, role)
        self.assertTrue(is_authorization_error(caught.exception), str(caught.exception))

    def test_authorizer_alone_misses_using_join(self) -> None:
        """Documents the SQLite gap that the second layer exists to close."""
        connection = self.connect("analyst")
        self.assertGreater(connection.execute(self.USING_JOIN).fetchone()[0], 0)

    def test_execute_guarded_blocks_using_and_natural_joins(self) -> None:
        connection = self.connect("analyst")
        self.assertGuardedBlocked(connection, self.USING_JOIN, "analyst")
        self.assertGuardedBlocked(connection, self.NATURAL_JOIN, "analyst")

    def test_execute_guarded_blocks_support_joining_catalog(self) -> None:
        connection = self.connect("support")
        self.assertGuardedBlocked(
            connection,
            "SELECT COUNT(*) FROM InvoiceLine JOIN Track USING (TrackId)",
            "support",
        )

    def test_execute_guarded_allows_permitted_queries(self) -> None:
        connection = self.connect("analyst")
        count = execute_guarded(connection, "SELECT COUNT(*) FROM Track", "analyst").fetchone()[0]
        self.assertEqual(count, TRACK_COUNT)
        rows = execute_guarded(
            connection,
            "WITH t AS (SELECT AlbumId FROM Track) "
            "SELECT Album.Title FROM Album JOIN t USING (AlbumId) LIMIT 2",
            "analyst",
        ).fetchall()
        self.assertEqual(len(rows), 2)

    def test_execute_guarded_still_blocks_writes_and_keeps_authorizer(self) -> None:
        connection = self.connect("analyst")
        self.assertGuardedBlocked(connection, "DELETE FROM Track", "analyst")
        self.assertBlocked(connection, "SELECT * FROM Customer")  # role still installed
        self.assertEqual(self.track_count(), TRACK_COUNT)

    def test_admin_runs_without_table_check(self) -> None:
        connection = self.connect("admin")
        count = execute_guarded(connection, self.USING_JOIN, "admin").fetchone()[0]
        self.assertGreater(count, 0)


class SupportRoleTests(GuardrailTestCase):
    def test_reads_billing_tables(self) -> None:
        connection = self.connect("support")
        rows = connection.execute(
            "SELECT Customer.CustomerId, SUM(Invoice.Total) FROM Customer "
            "JOIN Invoice USING (CustomerId) GROUP BY Customer.CustomerId"
        ).fetchall()
        self.assertGreater(len(rows), 0)

    def test_catalog_tables_and_writes_are_blocked(self) -> None:
        connection = self.connect("support")
        self.assertBlocked(connection, "SELECT COUNT(*) FROM Track")
        self.assertBlocked(connection, "DELETE FROM Invoice")


class AdminRoleTests(GuardrailTestCase):
    def test_can_write_to_the_working_copy(self) -> None:
        connection = self.connect("admin")
        connection.execute("DELETE FROM PlaylistTrack WHERE PlaylistId = 1")
        connection.commit()
        remaining = connection.execute(
            "SELECT COUNT(*) FROM PlaylistTrack WHERE PlaylistId = 1"
        ).fetchone()[0]
        self.assertEqual(remaining, 0)


class FileLevelOperationTests(GuardrailTestCase):
    """PRAGMA, ATTACH and load_extension are denied for every role, admin included."""

    def test_pragma_attach_and_load_extension_are_blocked(self) -> None:
        for role in sorted(VALID_ROLES):
            with self.subTest(role=role):
                connection = self.connect(role)
                self.assertBlocked(connection, "PRAGMA table_info(Track)")
                self.assertBlocked(connection, "ATTACH DATABASE ':memory:' AS other")
                self.assertBlocked(connection, "SELECT load_extension('anything')")

    def test_unknown_role_is_rejected(self) -> None:
        connection = self.connect(None)
        with self.assertRaises(ValueError):
            apply_role_guardrails(connection, "superuser")


class SchemaAndCleanupTests(GuardrailTestCase):
    def test_schema_lists_every_table(self) -> None:
        schema = describe_schema(self.connect(None))
        for table in ("Album", "Artist", "Customer", "Invoice", "Track"):
            self.assertIn(f"{table}(", schema)

    def test_clean_generated_sql_removes_model_wrappers(self) -> None:
        raw = "<think>planning...</think>\nHere is the query:\n```sql\nSELECT COUNT(*) FROM Track;\n```"
        self.assertEqual(clean_generated_sql(raw), "SELECT COUNT(*) FROM Track;")

    def test_clean_generated_sql_drops_a_leading_label(self) -> None:
        self.assertEqual(clean_generated_sql("SQL: SELECT 1"), "SELECT 1")


if __name__ == "__main__":
    unittest.main()
