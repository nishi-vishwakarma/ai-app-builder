"""What people see when something fails: plain words, no error codes, service names or program details.

The full technical details are written to the server log (where the app's owner can read them), never to the page.
"""

from __future__ import annotations

from typing import Any

SOMETHING_WENT_WRONG = "Something went wrong on our side. Please try again in a minute."
AI_BUSY = "The AI services are busy or out of free requests right now. Please try again in a few minutes."
AI_UNREADABLE = "The AI answered in a form the app could not read. Trying again usually works."
AI_LOCAL = ("The AI on your computer didn't answer. Keep this app open in a tab you can see, check that Ollama (or "
            "LM Studio) is running, then press Try again.")


GIT_PROBLEMS = {
    "not_found": "GitHub didn't let us open this project. Check the link; if the project is private, connect your "
                 "GitHub account first.",
    "auth": "GitHub didn't let us open this project. If it is private, connect your GitHub account first.",
    "ssh_key": "This link can't be opened from here. Use the project's https link (starting with https://github.com).",
    "host_key": "This link can't be opened from here. Use the project's https link (starting with https://github.com).",
    "network": "GitHub could not be reached. Please try again in a minute.",
    "timeout": "Copying the project from GitHub took too long. Please try again later.",
}


def git_problem(exc: Any) -> str:
    """One plain sentence for a failed git step. Branch and size messages are already plain and kept."""
    kind = getattr(exc, "kind", "other")
    if kind in ("branch", "too_large", "cancelled"):
        return getattr(exc, "message", "") or SOMETHING_WENT_WRONG
    return GIT_PROBLEMS.get(kind, "The project could not be copied from GitHub. Please try again in a minute.")


def ai_problem(exc: Any) -> str:
    """One plain sentence for an AI failure (AIUnavailableError or AIResponseError)."""
    details = getattr(exc, "details", None) or {}
    if details.get("reason") == "time_limit":
        return getattr(exc, "message", "") or AI_BUSY  # already plain: "This took longer than the 4-minute limit..."
    if type(exc).__name__ == "AIResponseError":
        return AI_UNREADABLE
    if details.get("local"):
        return AI_LOCAL
    return AI_BUSY
