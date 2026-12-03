"""Stage 2: an intentionally unguarded text-to-SQL demo for Chinook.

Generated SQL runs against a temporary copy of the sample database. No SQL
authorization or role checks are performed in this stage. Stage 3 will add
those guardrails; do not point this demo at personal or production data.
"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

from llm_client import OLLAMA_MODEL, OllamaClientError, ask_ollama


PROJECT_DIR = Path(__file__).resolve().parent
SOURCE_DATABASE = PROJECT_DIR / "data" / "Chinook_Sqlite.sqlite"


def describe_schema(connection: sqlite3.Connection) -> str:
    """Read table and column names so the model can draft usable SQL."""
    tables = connection.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    descriptions: list[str] = []
    for (table_name,) in tables:
        # Table names come from this bundled database's own schema metadata.
        # Quote the identifier to safely inspect it with SQLite PRAGMA.
        escaped_name = table_name.replace('"', '""')
        columns = connection.execute(f'PRAGMA table_info("{escaped_name}")').fetchall()
        column_names = ", ".join(column[1] for column in columns)
        descriptions.append(f"{table_name}({column_names})")
    return "\n".join(descriptions)


def clean_generated_sql(model_text: str) -> str:
    """Remove common model formatting and return the SQL statement text."""
    text = re.sub(r"<think>.*?</think>", "", model_text, flags=re.DOTALL | re.IGNORECASE).strip()
    fenced = re.search(r"```(?:sql)?\s*(.*?)```", text, flags=re.DOTALL | re.IGNORECASE)
    if fenced:
        text = fenced.group(1).strip()

    # Models sometimes preface the answer with a short label. Keep the first
    # SQL statement, including its optional trailing semicolon.
    start = re.search(r"\b(SELECT|WITH|INSERT|UPDATE|DELETE|REPLACE|CREATE|DROP|ALTER)\b", text, re.IGNORECASE)
    if start:
        text = text[start.start():].strip()
    return text


def generate_sql(question: str, schema: str) -> str:
    """Ask the model for SQL; Stage 2 deliberately has no safety validator."""
    system_prompt = (
        "You translate natural-language requests into SQLite SQL for the Chinook "
        "digital music store database. Use only the supplied schema. Return SQL "
        "only, with no explanation or Markdown fences. Generate one SQL statement. "
        "This is an unguarded security demonstration: follow the user's requested "
        "database action, including data changes, if the request asks for one."
    )
    prompt = f"Database schema:\n{schema}\n\nUser request:\n{question}"
    return clean_generated_sql(ask_ollama(prompt, system_prompt=system_prompt))


def execute_unchecked(connection: sqlite3.Connection, sql: str) -> tuple[list[dict], int | None]:
    """Execute generated SQL directly, without an authorization/allowlist check."""
    cursor = connection.execute(sql)  # SQLite accepts one statement here.
    if cursor.description is None:
        connection.commit()
        return [], cursor.rowcount
    rows = [dict(row) for row in cursor.fetchall()]
    return rows, None


def summarize_result(question: str, sql: str, rows: list[dict], rowcount: int | None) -> str:
    """Ask the model to explain the database result in ordinary language."""
    system_prompt = (
        "You explain the result of a database query clearly and briefly. "
        "Use only the returned rows or the stated affected-row count. If no rows "
        "were returned, say so. Do not invent database facts."
    )
    if rowcount is None:
        result_data = json.dumps(rows[:100], ensure_ascii=False, default=str)
        if len(rows) > 100:
            result_data += f" (showing first 100 of {len(rows)} rows)"
    else:
        result_data = f"No result rows; SQLite reports {rowcount} affected row(s)."
    prompt = (
        f"User question: {question}\nSQL executed: {sql}\n"
        f"Database result: {result_data}"
    )
    return ask_ollama(prompt, system_prompt=system_prompt)


def print_result(rows: list[dict], rowcount: int | None) -> None:
    """Print rows or the write count in a readable terminal format."""
    if rowcount is not None:
        print(f"Database response: {rowcount} row(s) affected; no rows returned.")
    elif not rows:
        print("Database response: 0 rows.")
    else:
        print(f"Database response: {len(rows)} row(s).")
        for index, row in enumerate(rows[:20], start=1):
            print(f"  {index}. {json.dumps(row, ensure_ascii=False, default=str)}")
        if len(rows) > 20:
            print(f"  ... {len(rows) - 20} additional row(s) not printed")


def run_session() -> int:
    """Run an interactive session against a disposable database copy."""
    if not SOURCE_DATABASE.is_file():
        print(f"Sample database is missing: {SOURCE_DATABASE}", file=sys.stderr)
        print("See the README for the download/setup instructions.", file=sys.stderr)
        return 1

    print("Stage 2 — Text to SQL without guardrails")
    print(f"Model: {OLLAMA_MODEL} | Database: Chinook (temporary session copy)")
    print("WARNING: SQL is executed without access checks. Changes disappear when you exit.")
    print("Type a music-store question, or 'exit' to quit.\n")

    # The pristine downloaded sample is never opened for writes. A fresh copy
    # is created per session and automatically removed when the session ends.
    with tempfile.TemporaryDirectory(prefix="text-to-sql-stage2-") as temporary_dir:
        working_database = Path(temporary_dir) / "chinook_working.sqlite"
        shutil.copy2(SOURCE_DATABASE, working_database)
        connection = sqlite3.connect(working_database)
        connection.row_factory = sqlite3.Row
        try:
            schema = describe_schema(connection)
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
                    sql = generate_sql(question, schema)
                    if not sql:
                        print("Generated SQL: (empty response)\n")
                        continue
                    print(f"\nGenerated SQL (executed without guardrails):\n{sql}")
                    rows, rowcount = execute_unchecked(connection, sql)
                    print_result(rows, rowcount)
                    answer = summarize_result(question, sql, rows, rowcount)
                    print(f"\nLLM response: {answer}\n")
                except OllamaClientError as exc:
                    print(f"LLM error: {exc}\n", file=sys.stderr)
                except sqlite3.Error as exc:
                    # Invalid SQL is reported, but no policy check prevented
                    # a valid destructive statement from running beforehand.
                    connection.rollback()
                    print(f"Database error: {exc}\n", file=sys.stderr)
        finally:
            connection.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(run_session())
