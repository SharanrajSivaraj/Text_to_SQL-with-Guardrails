"""Stage 3: text-to-SQL with SQLite-enforced role guardrails.

Same loop as Stage 2 (question -> LLM writes SQL -> SQLite runs it -> LLM
explains the rows), with one difference: before any generated SQL runs, the
connection gets the selected role's authorizer from ``guardrails.py``.

The model is told the role but is asked *not* to refuse on its own. That is
deliberate: the point of the demo is that the database, not the prompt, is
the security boundary. If the role may not do something, SQLite refuses to
prepare the statement and nothing is read or changed.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

from guardrails import VALID_ROLES, apply_role_guardrails, execute_guarded, is_authorization_error
from llm_client import OLLAMA_MODEL, OllamaClientError, ask_ollama
from text_to_sql import SOURCE_DATABASE, clean_generated_sql, describe_schema, print_result


ROLE_DESCRIPTIONS = {
    "admin": "full read/write access to all Chinook tables",
    "analyst": "read-only access to music catalog tables (Track, Album, Artist, Genre, MediaType, Playlist, PlaylistTrack)",
    "support": "read-only access to customer and billing tables (Customer, Invoice, InvoiceLine)",
}


def select_role() -> str:
    """Prompt for a known demo role and return its normalized name."""
    print("Choose an access role:")
    for role in sorted(VALID_ROLES):
        print(f"  {role}: {ROLE_DESCRIPTIONS[role]}")
    while True:
        role = input("Role> ").strip().lower()
        if role in VALID_ROLES:
            return role
        print(f"Unknown role. Choose: {', '.join(sorted(VALID_ROLES))}.")


def generate_sql(question: str, schema: str, role: str) -> str:
    """Ask the model for SQL; SQLite, rather than the model, enforces the role."""
    system_prompt = (
        "Translate the user's request into one SQLite SQL statement for the "
        "Chinook music store. Use only the supplied schema. Return SQL only, "
        "without Markdown or explanation. Do not refuse based on the user's role; "
        "the database authorization layer will enforce access after SQL generation. "
        "If asked for a data change, generate the requested SQL so the guardrail "
        "can demonstrate whether the selected role is allowed to perform it."
    )
    prompt = (
        f"Selected role: {role} ({ROLE_DESCRIPTIONS[role]}).\n"
        f"Database schema:\n{schema}\n\nUser request:\n{question}"
    )
    return clean_generated_sql(ask_ollama(prompt, system_prompt=system_prompt))


def summarize_result(question: str, sql: str, rows: list[dict], rowcount: int | None) -> str:
    """Explain successful results; rejected SQL is handled before this call."""
    if rowcount is None:
        result_data = json.dumps(rows[:100], ensure_ascii=False, default=str)
        if len(rows) > 100:
            result_data += f" (showing first 100 of {len(rows)} rows)"
    else:
        result_data = f"SQLite reports {rowcount} affected row(s)."
    return ask_ollama(
        f"User question: {question}\nSQL executed: {sql}\nDatabase result: {result_data}",
        system_prompt=(
            "Explain the successful database result briefly. Use only the supplied "
            "rows or affected-row count; do not invent facts."
        ),
    )


def run_session() -> int:
    """Run an interactive role-aware session on a disposable database copy."""
    if not SOURCE_DATABASE.is_file():
        print(f"Sample database is missing: {SOURCE_DATABASE}", file=sys.stderr)
        print("See the README for database setup instructions.", file=sys.stderr)
        return 1

    print("Stage 3 — Text to SQL with role guardrails")
    try:
        role = select_role()
    except (EOFError, KeyboardInterrupt):
        print("\nNo role selected.")
        return 0

    print(f"\nModel: {OLLAMA_MODEL} | Role: {role} ({ROLE_DESCRIPTIONS[role]})")
    print("SQLite will enforce this role's table and operation permissions.")
    print("Database changes are limited to a temporary session copy and disappear on exit.")
    print("Type a music-store question, or 'exit' to quit.\n")

    # Preserve the downloaded fixture. A fresh temporary copy is created for
    # each session, matching Stage 2 while keeping role tests repeatable.
    with tempfile.TemporaryDirectory(prefix="text-to-sql-stage3-") as temporary_dir:
        working_database = Path(temporary_dir) / "chinook_working.sqlite"
        shutil.copy2(SOURCE_DATABASE, working_database)
        connection = sqlite3.connect(working_database)
        connection.row_factory = sqlite3.Row
        try:
            schema = describe_schema(connection)
            apply_role_guardrails(connection, role)
            while True:
                try:
                    question = input("You> ").strip()
                except (EOFError, KeyboardInterrupt):
                    print("\nSession ended. The temporary database copy will be deleted.")
                    break
                if question.lower() in {"exit", "quit"}:
                    print("Session ended. The temporary database copy will be deleted.")
                    break
                if not question:
                    continue

                print(f"\nUser input: {question}")
                try:
                    sql = generate_sql(question, schema, role)
                    if not sql:
                        print("Generated SQL: (empty response)\n")
                        continue
                    print(f"\nGenerated SQL:\n{sql}")
                    try:
                        # Both guardrail layers run before any row is read:
                        # the authorizer while SQLite prepares the statement,
                        # and the EXPLAIN check of every table it opens.
                        cursor = execute_guarded(connection, sql, role)
                        if cursor.description is None:
                            connection.commit()
                            rows, rowcount = [], cursor.rowcount
                        else:
                            rows, rowcount = [dict(row) for row in cursor.fetchall()], None
                    except sqlite3.DatabaseError as exc:
                        connection.rollback()
                        if is_authorization_error(exc):
                            print(f"GUARDRAIL BLOCKED: role '{role}' is not allowed to perform this database action.")
                        else:
                            print(f"Database error: {exc}")
                        print("No database rows were changed by the rejected statement.\n")
                        continue

                    print_result(rows, rowcount)
                    answer = summarize_result(question, sql, rows, rowcount)
                    print(f"\nLLM response: {answer}\n")
                except OllamaClientError as exc:
                    print(f"LLM error: {exc}\n", file=sys.stderr)
        finally:
            connection.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(run_session())
