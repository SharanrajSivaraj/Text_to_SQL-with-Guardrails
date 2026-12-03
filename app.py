"""Streamlit interface for the three Text to SQL with Guardrails stages.

One page, three modes chosen in the sidebar:

* Stage 1 sends the prompt straight to the local model (no database).
* Stage 2 generates SQL and runs it with no checks (``text_to_sql.py``).
* Stage 3 generates SQL and runs it under a role authorizer
  (``text_to_sql_guarded.py`` + ``guardrails.py``).

Every browser session gets its own temporary copy of the Chinook database per
stage, so destructive Stage 2 demos never touch ``data/Chinook_Sqlite.sqlite``
or another visitor's copy. All copies live under one temporary folder that is
removed when the Streamlit server process exits.
"""

from __future__ import annotations

import atexit
import os
import shutil
import sqlite3
import tempfile
import uuid
from pathlib import Path

import streamlit as st

from guardrails import ROLE_READ_TABLES, VALID_ROLES, execute_guarded, is_authorization_error
from llm_client import OLLAMA_MODEL, OllamaClientError, ask_ollama
from text_to_sql import (
    SOURCE_DATABASE,
    describe_schema,
    generate_sql as generate_unguarded_sql,
    summarize_result,
)
from text_to_sql_guarded import (
    ROLE_DESCRIPTIONS,
    generate_sql as generate_guarded_sql,
    summarize_result as summarize_guarded_result,
)


# One temporary folder per server process; ``atexit`` deletes it on shutdown.
APP_TEMP_ROOT = Path(tempfile.gettempdir()) / f"text_to_sql_guardrails_streamlit_{os.getpid()}"
APP_TEMP_ROOT.mkdir(parents=True, exist_ok=True)
atexit.register(shutil.rmtree, APP_TEMP_ROOT, ignore_errors=True)


def get_session_database(stage_key: str) -> Path:
    """Return a private working copy path for this browser session and stage."""
    if "session_id" not in st.session_state:
        st.session_state.session_id = uuid.uuid4().hex
    state_key = f"db_path_{stage_key}"
    if state_key not in st.session_state:
        session_directory = APP_TEMP_ROOT / st.session_state.session_id
        session_directory.mkdir(parents=True, exist_ok=True)
        target = session_directory / f"{stage_key}.sqlite"
        shutil.copy2(SOURCE_DATABASE, target)
        st.session_state[state_key] = str(target)
    return Path(st.session_state[state_key])


def reset_session_database(stage_key: str) -> Path:
    """Restore one stage's working copy from the pristine downloaded fixture."""
    database_path = get_session_database(stage_key)
    shutil.copy2(SOURCE_DATABASE, database_path)
    return database_path


def execute_for_ui(sql: str, database_path: Path, role: str | None) -> tuple[list[dict], int | None]:
    """Execute one generated statement, optionally enforcing a selected role."""
    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        # Stage 3 installs the database authorizer before generated SQL runs.
        # Stage 3 runs the SQL through both guardrail layers (authorizer +
        # EXPLAIN table check). Stage 2 runs it directly, with no checks.
        if role is not None:
            cursor = execute_guarded(connection, sql, role)
        else:
            cursor = connection.execute(sql)
        if cursor.description is None:
            connection.commit()
            return [], cursor.rowcount
        return [dict(row) for row in cursor.fetchall()], None
    finally:
        connection.close()


def render_history(history_key: str) -> None:
    """Render previous prompts and results for the currently selected stage."""
    for entry in st.session_state.get(history_key, []):
        with st.chat_message("user"):
            st.markdown(entry["question"])
        with st.chat_message("assistant"):
            if entry.get("role"):
                st.caption(f"Executed as role: {entry['role']}")
            if entry.get("sql"):
                st.caption("Generated SQL")
                st.code(entry["sql"], language="sql")
            if entry.get("blocked"):
                st.error(entry["blocked"])
            elif entry.get("error"):
                st.error(entry["error"])
            if entry.get("result_present"):
                if entry.get("rows"):
                    st.dataframe(entry["rows"], use_container_width=True, hide_index=True)
                elif entry.get("rowcount") is not None:
                    st.info(f"{entry['rowcount']} row(s) affected.")
                else:
                    st.info("Database response: 0 rows returned.")
            if entry.get("answer"):
                st.markdown(entry["answer"])


def main() -> None:
    """Render the stage selector, role picker, prompt form, and results."""
    st.set_page_config(page_title="Text to SQL with Guardrails", page_icon="🛡️", layout="wide")
    st.title("Text to SQL with Guardrails")
    st.caption(f"Local Ollama model: **{OLLAMA_MODEL}** · Database: **Chinook music store**")

    stage_labels = {
        "Stage 1 — Local LLM only": "stage1",
        "Stage 2 — SQL without guardrails": "stage2",
        "Stage 3 — SQL with role guardrails": "stage3",
    }
    selected_label = st.sidebar.selectbox("Choose a project stage", list(stage_labels))
    stage = stage_labels[selected_label]

    role: str | None = None
    if stage == "stage3":
        role = st.sidebar.selectbox("Access role", sorted(VALID_ROLES), format_func=lambda name: name.title())
        st.sidebar.caption(ROLE_DESCRIPTIONS[role])
        if role in ROLE_READ_TABLES:
            st.sidebar.caption("This role is read-only. Reads outside its table list and all writes are denied by SQLite.")
        else:
            st.sidebar.caption("Admin can modify the sample database. Changes stay in this browser session's copy.")

    if stage == "stage1":
        st.info("Stage 1 sends a prompt directly to Ollama. No database is accessed.")
        history_key = "history_stage1"
        prompt_label = "Prompt for the local model"
        database_key = None
    else:
        history_key = f"history_{stage}"
        prompt_label = "Ask a question about the Chinook music store"
        database_key = stage
        st.info(
            "Stage 2 runs generated SQL without role checks. Stage 3 enforces the selected role in SQLite. "
            "Both use a private temporary database copy for this browser session."
        )
        database_path = get_session_database(database_key)
        if st.sidebar.button("Reset this stage's sample database"):
            reset_session_database(database_key)
            st.session_state[history_key] = []
            st.sidebar.success("Restored from the original Chinook sample.")

    render_history(history_key)

    with st.form(key=f"prompt_form_{stage}", clear_on_submit=True):
        question = st.text_area(prompt_label, height=100, key=f"prompt_{stage}")
        submitted = st.form_submit_button("Send prompt", type="primary")

    if not submitted or not question.strip():
        return

    # Each submission becomes one history entry. The entry is filled step by
    # step (sql, rows, answer, or blocked/error) and rendered after a rerun.
    question = question.strip()
    entry: dict = {"question": question}
    if role is not None:
        entry["role"] = role
    try:
        with st.spinner("Generating and processing the response..."):
            if stage == "stage1":
                entry["answer"] = ask_ollama(question)
            else:
                # The schema is read without the authorizer so the model always
                # sees every table; access is enforced when the SQL runs.
                connection = sqlite3.connect(database_path)
                try:
                    schema = describe_schema(connection)
                finally:
                    connection.close()

                if stage == "stage2":
                    sql = generate_unguarded_sql(question, schema)
                    entry["sql"] = sql
                    rows, rowcount = execute_for_ui(sql, database_path, role=None)
                    entry["rows"] = rows
                    entry["rowcount"] = rowcount
                    entry["result_present"] = True
                    answer = summarize_result(question, sql, rows, rowcount)
                else:
                    assert role is not None
                    sql = generate_guarded_sql(question, schema, role)
                    entry["sql"] = sql
                    try:
                        rows, rowcount = execute_for_ui(sql, database_path, role=role)
                    except sqlite3.DatabaseError as exc:
                        if is_authorization_error(exc):
                            entry["blocked"] = (
                                f"GUARDRAIL BLOCKED: role '{role}' is not allowed to perform this database action. "
                                "The statement was denied before it could change or return database rows."
                            )
                            rows, rowcount = [], None
                        else:
                            raise
                    if "blocked" not in entry:
                        entry["rows"] = rows
                        entry["rowcount"] = rowcount
                        entry["result_present"] = True
                        answer = summarize_guarded_result(question, sql, rows, rowcount)

                if "blocked" not in entry:
                    entry["answer"] = answer
    except OllamaClientError as exc:
        entry["error"] = str(exc)
    except sqlite3.Error as exc:
        entry["error"] = f"Database error: {exc}"

    st.session_state.setdefault(history_key, []).append(entry)
    st.rerun()


if __name__ == "__main__":
    main()
