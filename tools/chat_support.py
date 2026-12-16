"""Chat rendering guards and metadata for actual tool execution."""

import re
from typing import NamedTuple

from langchain_core.messages import ToolMessage


class ToolOutcome(NamedTuple):
    ok: bool
    record_id: int | None = None
    error_code: str | None = None


def tool_result(message, *, ok=True, record_id=None, error_code=None):
    # LangChain sends the message to the model and keeps the outcome in the local ToolMessage.
    return message, ToolOutcome(ok, record_id, error_code)


def tool_result_status(output):
    if not isinstance(output, ToolMessage):
        return "unconfirmed"
    if output.status == "error":
        return "failed"
    if isinstance(output.artifact, ToolOutcome):
        return "completed" if output.artifact.ok else "failed"
    if output.name == "get_weather":
        from tools.weather import WeatherReading

        return "completed" if isinstance(output.artifact, WeatherReading) else "unconfirmed"
    if output.name == "draft_email":
        from tools.email_tool import EmailDraft

        return "completed" if isinstance(output.artifact, EmailDraft) else "failed"
    return "unconfirmed"


# Keep the installed Streamlit Markdown parser and its HTML/URI checks. Also restrict
# explicit link destinations and disable automatic image loads in untrusted chat.
_DESTINATION = re.compile(r"(?P<start>\]\([\t \r\n]*|\]:[\t \r\n]*)(?P<angle><)?(?=[^\t \r\n<>)])")
_ALLOWED_URI = re.compile(r"(?:https?://|mailto:|#)", re.IGNORECASE)
_ANGLE_URI = re.compile(r"<(?P<uri>[A-Za-z][A-Za-z0-9+.-]{1,31}:[^\s<>]*)>")
_FENCE_LINE = re.compile(
    r"(?im)^([ \t>]*(?:(?:[-+*]|\d+[.)])[ \t]+)?(?:[\x60]{3,}|~{3,})[ \t]*)mermaid(?=[\s\x60~]|$)"
)


def safe_chat_markdown(text):
    """Restrict chat links before rendering with Streamlit HTML disabled."""
    text = text.replace("![", "&#33;[")
    text = _DESTINATION.sub(
        lambda match: match.group() if _ALLOWED_URI.match(text, match.end()) else match.group() + "#",
        text,
    )
    text = _ANGLE_URI.sub(
        lambda match: match.group() if _ALLOWED_URI.match(match["uri"]) else "&lt;" + match.group()[1:],
        text,
    )
    return _FENCE_LINE.sub(r"\1text", text)
