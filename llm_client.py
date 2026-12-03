"""Stage 1: a small command-line client for a locally running Ollama model.

This file intentionally has no third-party Python dependencies. It sends a
chat request to Ollama's local HTTP API and prints the model's response. Later
stages reuse the same connection pattern for text-to-SQL generation.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

# Ollama listens on this address by default. Environment variables make it
# possible to change the server or model without editing the source code.
OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen3:8b")


class OllamaClientError(RuntimeError):
    """Raised when the local model server cannot complete a request."""


def ask_ollama(
    prompt: str,
    *,
    system_prompt: str = "You are a helpful assistant. Answer clearly and concisely.",
    timeout_seconds: int = 120,
) -> str:
    """Send one prompt to Ollama and return its assistant response text."""
    # The system message makes this first-stage demo behave like a helpful
    # general assistant. Stage 2 will replace it with a SQL-generation prompt.
    payload: dict[str, Any] = {
        "model": OLLAMA_MODEL,
        "stream": False,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": prompt},
        ],
    }
    request = Request(
        f"{OLLAMA_BASE_URL}/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    try:
        with urlopen(request, timeout=timeout_seconds) as response:
            result = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise OllamaClientError(
            f"Ollama returned HTTP {exc.code}: {detail}. "
            f"Check that model '{OLLAMA_MODEL}' is available."
        ) from exc
    except URLError as exc:
        raise OllamaClientError(
            f"Could not reach Ollama at {OLLAMA_BASE_URL}. Start Ollama and try again. "
            "On macOS, open the Ollama app; alternatively run `ollama serve`."
        ) from exc
    except TimeoutError as exc:
        raise OllamaClientError(
            f"The request timed out after {timeout_seconds} seconds. "
            "The first model response can take longer while the model loads."
        ) from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise OllamaClientError(
            "Ollama returned a response that was not valid JSON."
        ) from exc

    # Validate the fields we rely on so API errors become useful messages.
    message = result.get("message", {})
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str):
        raise OllamaClientError(
            f"Ollama response did not include message content: {result}"
        )
    return content.strip()


def main() -> int:
    """Run a simple interactive conversation until the user exits."""
    print("Stage 1 — Local LLM chat (Ollama)")
    print(f"Server: {OLLAMA_BASE_URL} | Model: {OLLAMA_MODEL}")
    print("Type a prompt, or 'exit' to quit.\n")

    while True:
        try:
            prompt = input("You> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nGoodbye.")
            return 0

        if prompt.lower() in {"exit", "quit"}:
            print("Goodbye.")
            return 0
        if not prompt:
            continue

        try:
            answer = ask_ollama(prompt)
        except OllamaClientError as exc:
            print(f"\nError: {exc}\n", file=sys.stderr)
            return 1

        print(f"\nAssistant> {answer}\n")


if __name__ == "__main__":
    raise SystemExit(main())
