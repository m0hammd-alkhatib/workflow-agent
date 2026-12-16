"""Typed record mentions and the corresponding verified receipt references."""

import re

_TYPES = {
    "note": "note", "ملاحظة": "note", "الملاحظة": "note",
    "event": "event", "حدث": "event", "الحدث": "event",
    "contact": "contact", "جهة اتصال": "contact", "جهة الاتصال": "contact",
}
_OPERATIONS = {
    "save_note": "note", "update_note": "note", "add_event": "event",
    "update_event": "event", "add_contact": "contact",
}
_NUMBER = r"(\d{1,19})\b"
_BARE = re.compile(rf"(?<!\w)#{_NUMBER}")
_TYPED = re.compile(rf"\b({'|'.join(_TYPES)})\s+(?:#|(?:id|number|رقم|معرّف|معرف)\s+#?){_NUMBER}", re.IGNORECASE)
_RECEIPT = re.compile(rf"\b({'|'.join(_OPERATIONS)}) #{_NUMBER}")
_MAX_ID = 2**63 - 1


def record_mentions(text):
    """Read explicit references. A mention never establishes intent to write."""
    typed = set()
    typed_spans = set()
    for match in _TYPED.finditer(text):
        kind, digits = match.groups()
        typed_spans.add(match.start(2) - 1)
        if 0 < int(digits) <= _MAX_ID:
            typed.add((_TYPES[kind.casefold()], int(digits)))
    bare = {int(match[1]) for match in _BARE.finditer(text)
            if match.start() not in typed_spans and 0 < int(match[1]) <= _MAX_ID}
    return typed, bare


def receipt_references(receipt):
    return {(_OPERATIONS[operation], int(record_id)) for operation, record_id in _RECEIPT.findall(receipt)}
