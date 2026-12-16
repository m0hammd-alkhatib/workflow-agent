import logging
import re
import sqlite3
from contextlib import closing
from datetime import date as calendar_date
from typing import Annotated, NamedTuple

from langchain.tools import tool
from pydantic import Field

from tools.chat_support import ToolOutcome, tool_result

DB_NAME = "notes.db"
TOOL_PAGE_SIZE = 5
ToolPage = Annotated[int, Field(ge=1, le=1_000_000)]
RecordLookupId = Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)]
logger = logging.getLogger(__name__)
DB_ERROR = "تعذّر إكمال العملية في قاعدة البيانات. حاول مرة أخرى."


class DatabaseError(RuntimeError):
    """A database failure with a user-safe message."""


class NoteRecord(NamedTuple):
    id: int
    content: str


class EventRecord(NamedTuple):
    id: int
    title: str
    date: str
    time: str
    description: str


class CrudResult(NamedTuple):
    ok: bool
    message: str
    record_id: int | None = None


def init_db():
    """Create the existing tables on first start."""
    with closing(sqlite3.connect(DB_NAME)) as conn, conn:
        conn.execute('''
            CREATE TABLE IF NOT EXISTS notes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                content TEXT NOT NULL
            )
        ''')
        conn.execute('''
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                date TEXT,
                time TEXT,
                description TEXT
            )
        ''')
        conn.execute('''
            CREATE TABLE IF NOT EXISTS contacts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT UNIQUE
            )
        ''')


try:
    init_db()
except sqlite3.Error as error:
    logger.warning("SQLite initialization failed (%s)", type(error).__name__)


def _read_records(sql, params=()):
    try:
        with closing(sqlite3.connect(DB_NAME)) as conn:
            return conn.execute(sql, params).fetchall()
    except sqlite3.Error as error:
        logger.warning("SQLite read failed (%s)", type(error).__name__)
        raise DatabaseError(DB_ERROR) from None


def _write_record(sql, params, success, missing="", *, record_id=None):
    try:
        with closing(sqlite3.connect(DB_NAME)) as conn, conn:
            cursor = conn.execute(sql, params)
            if missing and cursor.rowcount == 0:
                return CrudResult(False, missing)
            return CrudResult(True, success, cursor.lastrowid if record_id is None else record_id)
    except sqlite3.Error as error:
        logger.warning("SQLite write failed (%s)", type(error).__name__)
        return CrudResult(False, DB_ERROR)


def tool_page_params(page):
    return TOOL_PAGE_SIZE + 1, (page - 1) * TOOL_PAGE_SIZE


def tool_preview_sql(column, max_chars):
    # Column names and limits are constants at the call sites.
    return (
        f"CASE WHEN length({column}) > {max_chars} OR instr({column}, char(0)) > 0 "
        f"THEN substr({column}, 1, {max_chars}) || ' … [جزء من النص؛ افتح السجل للنص الكامل]' "
        f"ELSE {column} END"
    )


def tool_page_result(rows, page, render, empty):
    if not rows:
        return tool_result(empty if page == 1 else "لا سجلات إضافية في هذه الصفحة.")
    content = render(rows[:TOOL_PAGE_SIZE])
    if len(rows) > TOOL_PAGE_SIZE:
        content += f"\nتوجد سجلات إضافية. استخدم page={page + 1} مع الطلب نفسه."
    return tool_result(content)


def read_note_records(query=None, *, tool_page=None, record_id=None):
    content = "content" if tool_page is None else tool_preview_sql("content", 4000)
    sql = f"SELECT id, {content} FROM notes"
    conditions = []
    params = ()
    if query is not None:
        conditions.append("content LIKE ?")
        params += (f"%{query}%",)
    if record_id is not None:
        conditions.append("id = ?")
        params += (record_id,)
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    sql += " ORDER BY id"
    if tool_page is not None:
        sql += " LIMIT ? OFFSET ?"
        params += tool_page_params(tool_page)
    return [NoteRecord(*row) for row in _read_records(sql, params)]


def read_event_records(query="", date_filter="", *, tool_page=None, record_id=None):
    fields = "title, date, time, description"
    if tool_page is not None:
        fields = ", ".join(tool_preview_sql(field, limit) for field, limit in (
            ("title", 500), ("date", 32), ("time", 32), ("description", 3500),
        ))
    sql = f"SELECT id, {fields} FROM events"
    conditions = []
    params = []
    if record_id is not None:
        conditions.append("id = ?")
        params.append(record_id)
    if query:
        conditions.append("(title LIKE ? OR description LIKE ?)")
        params.extend([f"%{query}%", f"%{query}%"])
    if date_filter:
        conditions.append("date LIKE ?")
        params.append(f"%{date_filter}%")
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    sql += " ORDER BY date, time, id"
    if tool_page is not None:
        sql += " LIMIT ? OFFSET ?"
        params.extend(tool_page_params(tool_page))
    return [
        EventRecord(identifier, title, date or "", time or "", description or "")
        for identifier, title, date, time, description in _read_records(sql, params)
    ]


def update_target_exists(tool_name, record_id):
    table = {"update_note": "notes", "update_event": "events"}[tool_name]
    return bool(_read_records(f"SELECT 1 FROM {table} WHERE id = ?", (record_id,)))


def _valid_id(identifier):
    return type(identifier) is int and 0 < identifier <= 2**63 - 1


def create_note_record(content):
    if not content.strip():
        return CrudResult(False, "يرجى إدخال نص الملاحظة.")
    return _write_record("INSERT INTO notes (content) VALUES (?)", (content,), "تم حفظ الملاحظة بنجاح.")


def update_note_record(note_id, content):
    if not _valid_id(note_id):
        return CrudResult(False, "معرّف الملاحظة غير صالح.")
    if not content.strip():
        return CrudResult(False, "يرجى إدخال نص الملاحظة.")
    return _write_record(
        "UPDATE notes SET content = ? WHERE id = ?", (content, note_id),
        "تم تعديل الملاحظة بنجاح.", "الملاحظة غير موجودة.", record_id=note_id,
    )


def delete_note_record(note_id):
    if not _valid_id(note_id):
        return CrudResult(False, "معرّف الملاحظة غير صالح.")
    return _write_record("DELETE FROM notes WHERE id = ?", (note_id,), "تم حذف الملاحظة بنجاح.", "الملاحظة غير موجودة.")


def _event_schedule_error(date, time):
    if date not in ("", None):
        try:
            if calendar_date.fromisoformat(date).isoformat() != date:
                raise ValueError
        except (TypeError, ValueError):
            return "أدخل تاريخًا صالحًا بصيغة YYYY-MM-DD أو اتركه فارغًا."
    if time not in ("", None) and (
        not isinstance(time, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", time)
    ):
        return "أدخل وقتًا صالحًا بصيغة HH:MM بنظام 24 ساعة أو اتركه فارغًا."
    return None


def create_event_record(title, date="", time="", description=""):
    if not title.strip():
        return CrudResult(False, "يرجى إدخال عنوان الحدث.")
    if error := _event_schedule_error(date, time):
        return CrudResult(False, error)
    return _write_record(
        "INSERT INTO events (title, date, time, description) VALUES (?, ?, ?, ?)",
        (title, date, time, description), "تم إضافة الحدث بنجاح.",
    )


def update_event_record(event_id, *, title=None, date=None, time=None, description=None):
    if not _valid_id(event_id):
        return CrudResult(False, "معرّف الحدث غير صالح.")
    if title is not None and not title.strip():
        return CrudResult(False, "يرجى إدخال عنوان الحدث.")
    if error := _event_schedule_error(date, time):
        return CrudResult(False, error)
    fields = {
        column: value
        for column, value in (("title", title), ("date", date), ("time", time), ("description", description))
        if value is not None
    }
    if not fields:
        return CrudResult(False, "يرجى تحديد حقل واحد على الأقل لتعديله.")
    assignments = ", ".join(f"{column} = ?" for column in fields)
    return _write_record(
        f"UPDATE events SET {assignments} WHERE id = ?", (*fields.values(), event_id),
        "تم تعديل الحدث بنجاح.", "الحدث غير موجود.", record_id=event_id,
    )


def delete_event_record(event_id):
    if not _valid_id(event_id):
        return CrudResult(False, "معرّف الحدث غير صالح.")
    return _write_record("DELETE FROM events WHERE id = ?", (event_id,), "تم حذف الحدث بنجاح.", "الحدث غير موجود.")


def _format_notes(records, heading):
    return heading + "\n" + "".join(f"- [{record.id}]: {record.content}\n" for record in records)


def _format_events(records, heading):
    lines = [heading]
    for record in records:
        date = f" {record.date}" if record.date else ""
        time = f" في {record.time}" if record.time else ""
        description = f" - {record.description}" if record.description else ""
        lines.append(f"- [{record.id}] {record.title}{date}{time}{description}")
    return "\n".join(lines) + "\n"


@tool(response_format="content_and_artifact")
def save_note(note: str) -> tuple[str, ToolOutcome]:
    """Propose a new note."""
    result = create_note_record(note)
    return tool_result(result.message, ok=result.ok, record_id=result.record_id)


@tool(response_format="content_and_artifact")
def get_notes(page: ToolPage = 1, note_id: RecordLookupId = 0) -> tuple[str, ToolOutcome]:
    """Read one note by ID, or explicitly specify a page to list notes."""
    try:
        records = read_note_records(tool_page=1 if note_id else page, record_id=note_id or None)
    except DatabaseError:
        return tool_result(DB_ERROR, ok=False)
    return tool_page_result(
        records, 1 if note_id else page, lambda rows: _format_notes(rows, "الملاحظات المحفوظة:"),
        "لا توجد ملاحظة بالمعرّف المحدد." if note_id else "لا توجد أي ملاحظات محفوظة حالياً.",
    )


@tool(response_format="content_and_artifact")
def add_event(title: str, date: str = "", time: str = "", description: str = "") -> tuple[str, ToolOutcome]:
    """Propose an event. Date YYYY-MM-DD; time HH:MM."""
    result = create_event_record(title, date, time, description)
    return tool_result(result.message, ok=result.ok, record_id=result.record_id)


@tool(response_format="content_and_artifact")
def list_events(page: ToolPage = 1, event_id: RecordLookupId = 0) -> tuple[str, ToolOutcome]:
    """Read one event by ID, or explicitly specify a page to list events."""
    try:
        records = read_event_records(tool_page=1 if event_id else page, record_id=event_id or None)
    except DatabaseError:
        return tool_result(DB_ERROR, ok=False)
    return tool_page_result(
        records, 1 if event_id else page, lambda rows: _format_events(rows, "الأحداث والمحفوظات:"),
        "لا يوجد حدث بالمعرّف المحدد." if event_id else "لا توجد أحداث محفوظة حالياً.",
    )


@tool(response_format="content_and_artifact")
def search_notes(query: str, page: ToolPage = 1) -> tuple[str, ToolOutcome]:
    """Search note text by page."""
    query = query.strip()
    if not query:
        return tool_result("يرجى إدخال كلمة للبحث في الملاحظات.", ok=False)
    try:
        records = read_note_records(query, tool_page=page)
    except DatabaseError:
        return tool_result(DB_ERROR, ok=False)
    return tool_page_result(
        records, page, lambda rows: _format_notes(rows, "نتائج البحث في الملاحظات:"), "لا توجد ملاحظات تطابق البحث."
    )


@tool(response_format="content_and_artifact")
def search_events(query: str = "", date_filter: str = "", page: ToolPage = 1) -> tuple[str, ToolOutcome]:
    """Search events by text or YYYY-MM-DD, by page."""
    query, date_filter = query.strip(), date_filter.strip()
    if not query and not date_filter:
        return tool_result("يرجى إدخال كلمة للبحث أو تاريخ للفلترة (بصيغة YYYY-MM-DD).", ok=False)
    try:
        records = read_event_records(query, date_filter, tool_page=page)
    except DatabaseError:
        return tool_result(DB_ERROR, ok=False)
    return tool_page_result(
        records, page, lambda rows: _format_events(rows, "نتائج البحث في الأحداث:"), "لا توجد أحداث تطابق البحث."
    )


@tool(response_format="content_and_artifact")
def update_note(note_id: int, new_content: str) -> tuple[str, ToolOutcome]:
    """Propose replacing a note's text by ID."""
    result = update_note_record(note_id, new_content)
    return tool_result(result.message, ok=result.ok, record_id=result.record_id)


@tool
def delete_note(note_id: int) -> str:
    """حذف ملاحظة موجودة باستخدام رقمها (ID)."""
    return delete_note_record(note_id).message


@tool(response_format="content_and_artifact")
def update_event(event_id: int, title: str = "", date: str = "", time: str = "", description: str = "") -> tuple[str, ToolOutcome]:
    """Propose event changes by ID. Only supplied fields change. Date YYYY-MM-DD; time HH:MM."""
    result = update_event_record(
        event_id, title=title or None, date=date or None, time=time or None, description=description or None,
    )
    return tool_result(result.message, ok=result.ok, record_id=result.record_id)


@tool
def delete_event(event_id: int) -> str:
    """حذف حدث موجود باستخدام رقمه (ID)."""
    return delete_event_record(event_id).message
