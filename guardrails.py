"""SQLite authorizer rules used by Stage 3 before generated SQL can run.

The checks live in SQLite's authorizer callback, so access is checked by the
database engine while it compiles (prepares) the SQL, rather than by trusting
the LLM. SQLite calls ``authorize`` once for every action a statement needs:
reading a column, inserting into a table, calling a function, running a
PRAGMA, and so on. Returning ``SQLITE_DENY`` for any one of them makes the
whole statement fail before a single row is read or changed.

How a denial looks to the caller:

* a denied operation (DELETE, PRAGMA, ...) raises ``sqlite3.DatabaseError``
  with the message "not authorized";
* a denied column read raises it with "access to <table>.<column> is
  prohibited".

``is_authorization_error`` recognises both, so the CLI and the UI can report
"GUARDRAIL BLOCKED" instead of a generic database error.

Second layer: the authorizer alone is not airtight. SQLite does not report the
right-hand table's shared column of ``JOIN ... USING (col)`` or ``NATURAL
JOIN`` to the callback, so an analyst could join a billing table that way.
``execute_guarded`` therefore also compiles the statement with ``EXPLAIN`` and
checks every table or index the bytecode program opens (``OpenRead`` /
``OpenWrite`` root pages) against the role's table list before running it.
Callers should always run generated SQL through ``execute_guarded``.
"""

from __future__ import annotations

import sqlite3


# Analysts can explore the music catalog, while support can see customer and
# billing records. Both are read-only. Admins can modify the sample database.
ROLE_READ_TABLES: dict[str, frozenset[str]] = {
    "analyst": frozenset(
        {"Album", "Artist", "Genre", "MediaType", "Playlist", "PlaylistTrack", "Track"}
    ),
    "support": frozenset({"Customer", "Invoice", "InvoiceLine"}),
}
VALID_ROLES = frozenset({"admin", *ROLE_READ_TABLES})


def is_authorization_error(exc: BaseException) -> bool:
    """Return True when SQLite rejected a statement because of the authorizer.

    Python 3.11+ exposes the SQLite result code (``SQLITE_AUTH``). Older
    versions only have the message text, so both are checked.
    """
    if getattr(exc, "sqlite_errorcode", None) == getattr(sqlite3, "SQLITE_AUTH", 23):
        return True
    message = str(exc).lower()
    return "not authorized" in message or "is prohibited" in message


# Bytecode instructions that open a b-tree (a table or an index) in a database.
# For these, p2 is the b-tree's root page and p3 the database number (0 = main).
_OPEN_OPCODES = frozenset({"OpenRead", "OpenWrite", "ReopenIdx"})
_SCHEMA_ROOT_PAGE = 1  # sqlite_master (sqlite_schema) always starts at page 1.


def _root_page_owners(connection: sqlite3.Connection) -> dict[int, str]:
    """Map every table/index root page in the main database to its table name."""
    owners = {_SCHEMA_ROOT_PAGE: "sqlite_master"}
    rows = connection.execute(
        "SELECT tbl_name, rootpage FROM main.sqlite_master WHERE rootpage > 0"
    ).fetchall()
    owners.update({int(rootpage): str(table) for table, rootpage in rows})
    return owners


def execute_guarded(connection: sqlite3.Connection, sql: str, role: str) -> sqlite3.Cursor:
    """Run one generated statement under the role's authorizer and table check.

    1. Read the root-page -> table map with the authorizer removed (read-only
       roles may not read ``sqlite_master`` themselves), then reinstall the role.
    2. For read-only roles, compile ``EXPLAIN <sql>``. The authorizer already
       runs at this step, so a denied action fails here. Then reject the
       statement if its program opens any table, or an index of any table,
       outside the role's list. ``EXPLAIN`` only compiles; it reads no data.
    3. Execute the statement (the authorizer checks it once more).

    A rejection raises ``sqlite3.DatabaseError`` with "not authorized" in the
    message, so ``is_authorization_error`` treats both layers the same way.
    """
    normalized_role = role.strip().lower()
    # Allow-all authorizer instead of ``None``: removing an authorizer with
    # ``None`` is only supported from Python 3.11.
    connection.set_authorizer(lambda *_args: sqlite3.SQLITE_OK)
    try:
        owners = _root_page_owners(connection)
    finally:
        apply_role_guardrails(connection, normalized_role)

    allowed_tables = ROLE_READ_TABLES.get(normalized_role)
    if allowed_tables is not None:  # admin has no table list and skips this check
        for row in connection.execute(f"EXPLAIN {sql}"):
            opcode, root_page, database_number = row[1], row[3], row[4]
            if opcode not in _OPEN_OPCODES or database_number != 0:
                continue  # temporary/ephemeral b-trees hold no stored data
            table = owners.get(root_page)
            if table not in allowed_tables:
                raise sqlite3.DatabaseError(
                    f"not authorized: role '{normalized_role}' may not read "
                    f"table {table or f'at root page {root_page}'}"
                )
    return connection.execute(sql)


def apply_role_guardrails(connection: sqlite3.Connection, role: str) -> None:
    """Install table and operation permissions on an open SQLite connection."""
    normalized_role = role.strip().lower()
    if normalized_role not in VALID_ROLES:
        raise ValueError(f"Unknown role {role!r}. Choose one of: {', '.join(sorted(VALID_ROLES))}.")

    # SQLite PRAGMA, ATTACH, and DETACH can alter database behavior or reach
    # files beyond this demo database. Keep those blocked for every role.
    always_denied = {
        getattr(sqlite3, "SQLITE_PRAGMA", -1),
        getattr(sqlite3, "SQLITE_ATTACH", -1),
        getattr(sqlite3, "SQLITE_DETACH", -1),
    }

    def authorize(action: int, arg1: str | None, arg2: str | None,
                  database_name: str | None, source: str | None) -> int:
        """Return SQLite's allow/deny code for one requested database action."""
        del database_name, source  # These callback values are not needed here.
        if action in always_denied:
            return sqlite3.SQLITE_DENY

        # Loading native SQLite extensions is never part of this project.
        if action == getattr(sqlite3, "SQLITE_FUNCTION", -1):
            function_name = (arg2 or arg1 or "").lower()
            if function_name == "load_extension":
                return sqlite3.SQLITE_DENY
            # Read-only analytics need ordinary SQLite functions such as
            # COUNT, SUM, COALESCE, and string concatenation helpers.
            if normalized_role != "admin":
                return sqlite3.SQLITE_OK

        # Admin gets all normal operations within the current sample database.
        # The file-level operations above remain blocked for every role.
        if normalized_role == "admin":
            return sqlite3.SQLITE_OK

        # Other roles are strictly read-only: allow SELECT and reads only from
        # their own table list; deny every other SQLite action (writes, DDL,
        # transaction control, and attempts to inspect system tables).
        if action == getattr(sqlite3, "SQLITE_SELECT", -1):
            return sqlite3.SQLITE_OK
        if action == getattr(sqlite3, "SQLITE_RECURSIVE", -1):
            return sqlite3.SQLITE_OK
        if action == getattr(sqlite3, "SQLITE_READ", -1):
            allowed_tables = ROLE_READ_TABLES[normalized_role]
            return sqlite3.SQLITE_OK if arg1 in allowed_tables else sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_DENY

    connection.set_authorizer(authorize)
