"""Outcome hints shared by Hands and hosts reading current or legacy results."""

from typing import Any


def hands_failure_flags(error: object, *, not_submitted: object = False) -> dict[str, bool]:
    # Session setup can fail with the very same errors as a submitted goal.
    # Older plugins did not report the stage. Keep their outcomes conservative.
    if not_submitted is True:
        return {"not_submitted": True}
    if error in ("hermes_timeout", "hermes_unreachable", "hermes_bad_response"):
        return {"result_unconfirmed": True}
    return {}


def annotate_hands_result(row: dict[str, Any]) -> None:
    """Annotate a presentation copy, leaving stored handoff summaries intact."""
    if row.get("status") == "failed" or row.get("last_status") == "failed":
        row["last_summary"] = ""
    error = row.get("last_error") or row.get("error")
    if error:
        row.update(hands_failure_flags(error, not_submitted=row.get("not_submitted")))
