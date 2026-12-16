"""Validated operation scope shared by the model boundary and both user interfaces."""

import hashlib
import json
from dataclasses import dataclass
from email.errors import HeaderParseError
from typing import Literal
from unicodedata import category

from pydantic import ValidationError

ACTION_TOOLS = frozenset({"save_note", "add_event", "update_note", "update_event", "add_contact", "draft_email"})
TARGET_FIELDS = {"update_note": "note_id", "update_event": "event_id"}


@dataclass(frozen=True)
class Action:
    name: str
    fields: str

    @property
    def arguments(self):
        return json.loads(self.fields)

    @property
    def key(self):
        return hashlib.sha256(f"{self.name}:{self.fields}".encode("ascii")).digest()


@dataclass(frozen=True)
class ActionContract:
    kind: Literal["informational", "actionable", "proposal", "ambiguous", "unsupported"] = "informational"
    operations: tuple[Action, ...] = ()
    missing_fields: tuple[str, ...] = ()
    request_scope_known: bool = True


def validate_action(tool, fields):
    """Validate the scope before presenting it for approval or dispatching a write."""
    from tools.db import _event_schedule_error, _valid_id
    from tools.email_tool import EmailValidationError, make_email_draft, validate_mailbox

    if not isinstance(fields, dict) or fields.keys() - tool.args_schema.model_fields.keys():
        return None
    try:
        args = tool.args_schema.model_validate(fields, strict=True).model_dump(mode="json")
        args_text = (value for value in args.values() if isinstance(value, str))
        # Bidi overrides and terminal/HTML controls could change what an approval appears to contain.
        if any(category(char) in {"Cc", "Cf", "Cs"} and char not in "\r\n\t\u200c\u200d"
               for value in args_text for char in value):
            return None
        if tool.name in TARGET_FIELDS and not _valid_id(args[TARGET_FIELDS[tool.name]]):
            return None
        if tool.name in {"add_event", "update_event"}:
            if _event_schedule_error(args["date"], args["time"]):
                return None
            if tool.name == "add_event" and not args["title"].strip():
                return None
            if tool.name == "update_event" and not any(args[field].strip() for field in ("title", "date", "time", "description")):
                return None
            if args["title"] and not args["title"].strip():
                return None
        required_text = {"save_note": "note", "update_note": "new_content", "add_contact": "name"}.get(tool.name)
        if required_text and not args[required_text].strip():
            return None
        if tool.name == "add_contact":
            args["email"] = validate_mailbox(args["email"])
        if tool.name == "draft_email":
            draft = make_email_draft(args["to_email"], args["subject"], args["body"])
            args = {"to_email": draft.recipient, "subject": draft.subject, "body": draft.body}
    except (ValidationError, ValueError, HeaderParseError, EmailValidationError):
        return None
    return Action(tool.name, json.dumps(args, sort_keys=True, ensure_ascii=True, separators=(",", ":")))


def parse_user_contract(text, tools, *, limit, max_chars):
    """Parse explicit /action and /propose commands from the user's own input."""
    parts = text.split(maxsplit=1)
    if not parts or parts[0] not in {"/action", "/propose"}:
        return ActionContract()
    propose = parts[0] == "/propose"
    payload = parts[1] if len(parts) > 1 else ""
    if len(payload) > max_chars:
        return ActionContract("ambiguous")
    try:
        def unique_fields(pairs):
            fields = dict(pairs)
            if len(fields) != len(pairs):
                raise ValueError
            return fields

        submitted = json.loads(payload, object_pairs_hook=unique_fields)
    except (ValueError, RecursionError):
        return ActionContract("ambiguous")
    entries = submitted if isinstance(submitted, list) else [submitted]
    if not 1 <= len(entries) <= limit:
        return ActionContract("ambiguous")
    operations = []
    for entry in entries:
        if not isinstance(entry, dict) or entry.keys() != {"tool", "args"} or not isinstance(entry["tool"], str):
            return ActionContract("ambiguous")
        name = entry["tool"]
        if name not in (TARGET_FIELDS if propose else ACTION_TOOLS):
            return ActionContract("unsupported")
        operation = validate_action(tools[name], entry["args"])
        if operation is None:
            return ActionContract("ambiguous", missing_fields=missing_update_fields(name, entry["args"]))
        if operation in operations:
            return ActionContract("ambiguous")
        operations.append(operation)
    return ActionContract("proposal" if propose else "actionable", tuple(operations))


def missing_update_fields(name, fields):
    if name not in TARGET_FIELDS or not isinstance(fields, dict):
        return ()
    target = TARGET_FIELDS[name]
    required = [target] if fields.get(target) is None else []
    if name == "update_note":
        content = fields.get("new_content")
        if content is None or isinstance(content, str) and not content.strip():
            required.append("new_content")
    elif all(fields.get(key) is None or isinstance(fields[key], str) and not fields[key].strip()
             for key in ("title", "date", "time", "description")):
        required.append("event_changes")
    return tuple(required)


def proposal_text(operations):
    return json.dumps(
        [{"tool": op.name, "args": op.arguments} for op in operations], ensure_ascii=False, indent=2,
    )
