"""Localized, escaped Streamlit presentation for verified chat actions."""

import html
import re
from dataclasses import dataclass
from unicodedata import bidirectional

from tools.action_contracts import Action, TARGET_FIELDS
from tools.request_outcomes import tool_label


# Each action has review, approval and confirmed labels in English and Arabic.
_ACTIONS = {
    "save_note": (("New note", "ملاحظة جديدة"), ("Create note", "إنشاء الملاحظة"), ("Note created.", "تم إنشاء الملاحظة.")),
    "update_note": (("Update note", "تعديل ملاحظة"), ("Update note", "تعديل الملاحظة"), ("Note updated.", "تم تعديل الملاحظة.")),
    "add_event": (("New event", "حدث جديد"), ("Create event", "إنشاء الحدث"), ("Event created.", "تم إنشاء الحدث.")),
    "update_event": (("Update event", "تعديل حدث"), ("Update event", "تعديل الحدث"), ("Event updated.", "تم تعديل الحدث.")),
    "add_contact": (("New contact", "جهة اتصال جديدة"), ("Add contact", "إضافة جهة الاتصال"), ("Contact added.", "تمت إضافة جهة الاتصال.")),
    "draft_email": (
        ("Email draft", "مسودة بريد"), ("Prepare draft", "تحضير المسودة"),
        ("Email draft prepared for review.", "تم تحضير مسودة البريد للمراجعة."),
    ),
}
_FIELDS = {
    "note": ("Note", "الملاحظة"),
    "new_content": ("New note text", "النص الجديد"),
    "title": ("Title", "العنوان"),
    "date": ("Date", "التاريخ"),
    "time": ("Time", "الوقت"),
    "description": ("Description", "الوصف"),
    "name": ("Name", "الاسم"),
    "email": ("Email address", "عنوان البريد"),
    "to_email": ("Recipient", "المستلم"),
    "subject": ("Subject", "الموضوع"),
    "body": ("Message", "الرسالة"),
}
_FIELD_ORDER = {
    "save_note": ("note",),
    "update_note": ("new_content",),
    "add_event": ("title", "date", "time", "description"),
    "update_event": ("title", "date", "time", "description"),
    "add_contact": ("name", "email"),
    "draft_email": ("to_email", "subject", "body"),
}
_CONFIRM_FIELDS = {
    "add_event": ("title", "date", "time"),
    "update_event": ("title", "date", "time"),
    "add_contact": ("name",),
    "draft_email": ("subject",),
}
_LTR_FIELDS = {"date", "time", "email", "to_email"}

_OUTCOMES = {
    "review": (
        ("Awaiting approval", "بانتظار الموافقة"),
        ("Nothing has run yet. Only the actions shown here are eligible for approval.",
         "لم تُنفّذ أي عملية بعد. الموافقة تشمل العمليات المعروضة هنا فقط."),
    ),
    "completed": (("Confirmed", "تم التأكيد"), ("", "")),
    "approved_only": (("Approved changes applied", "نُفّذت العمليات المعتمدة"), ("", "")),
    "partial": (
        ("Partially completed", "اكتمل جزئيًا"),
        ("Some steps are incomplete. Confirmed changes are saved.", "لم تكتمل بعض الخطوات. حُفظت التغييرات المؤكّدة."),
    ),
    "confirmed_only": (
        ("Results available", "النتائج متاحة"),
        ("Tools returned results. An AI reply is unavailable.", "أعادت الأدوات نتائج، وتعذّر توليد رد المساعد."),
    ),
    "failed": (("Failed", "تعذّر التنفيذ"), ("No changes were confirmed.", "لم تتأكّد أي تغييرات.")),
    "rejected": (("Not started", "لم يبدأ التنفيذ"), ("The request could not start.", "تعذّر بدء الطلب.")),
    "uncertain": (
        ("Outcome uncertain", "النتيجة غير مؤكّدة"),
        ("Check the record before submitting the operation again.", "تحقّق من السجل قبل إعادة تقديم العملية."),
    ),
    "cancelled": (("Cancelled", "أُلغي الاقتراح"), ("No proposed changes were applied.", "لم تُطبّق التغييرات المقترحة.")),
    "clarify": (
        ("Details needed", "يلزم توضيح"),
        ("Specify the action and fill in its required details.", "حدّد العملية وأكمل تفاصيلها المطلوبة."),
    ),
    "unsupported": (("Unavailable", "غير متاحة"), ("This action is unavailable in chat.", "هذه العملية غير متاحة في المحادثة.")),
    "answered": (("AI response", "ردّ من النموذج"), ("", "")),
    "unverified_claim": (
        ("Operation not verified", "لم يُتحقّق من تنفيذ العملية"),
        ("The app has no execution receipt for this request.", "لا يوجد إيصال تنفيذ لهذا الطلب."),
    ),
    "queued": (("Working", "جارٍ التنفيذ"), ("", "")),
    "running": (("Working", "جارٍ التنفيذ"), ("", "")),
}
_INCOMPLETE = {
    "failed": ("Failed", "تعذّر"),
    "blocked": ("Not started", "لم يبدأ"),
    "unconfirmed": ("Unconfirmed", "غير مؤكّد"),
    "invalid": ("Invalid fields", "حقول غير صالحة"),
    "not_found": ("Record not found", "السجل غير موجود"),
    "lookup_failed": ("Record could not be checked", "تعذّر التحقّق من السجل"),
    "target_mismatch": ("Target differs from the reference", "الهدف مختلف عن المرجع"),
    "draft_pending": ("Pending email draft", "مسودة بريد بانتظار المراجعة"),
    "weather_confirmation": ("City confirmation needed", "يلزم تأكيد المدينة"),
}


@dataclass(frozen=True)
class ChatActionView:
    proposed: tuple[Action, ...] = ()
    confirmed: tuple[Action, ...] = ()
    incomplete: tuple[tuple[str, str], ...] = ()
    attachment_ready: bool = False
    notices: tuple[str, ...] = ()


def markdown_is_arabic(text):
    """Use prose to choose list direction, ignoring fenced code, URLs and inline code."""
    fence = None
    prose = []
    for line in text.splitlines():
        marker = re.match(r"^\s*(`{3,}|~{3,})", line)
        if marker and (fence is None or fence == marker[1][0]):
            fence = marker[1][0] if fence is None else None
        elif fence is None:
            prose.append(re.sub(r"https?://\S+|`[^`]*`", "", line))
    directions = [bidirectional(char) for char in "\n".join(prose)]
    return directions.count("AL") > directions.count("L")


def approve_label(actions, arabic):
    if len(actions) == 1:
        return _ACTIONS[actions[0].name][1][arabic]
    return ("Approve shown actions", "الموافقة على العمليات المعروضة")[arabic]


def _action_card(action, arabic, *, confirmed=False):
    args = action.arguments
    title = _ACTIONS[action.name][2 if confirmed else 0][arabic]
    fields = []
    if not confirmed and (target := TARGET_FIELDS.get(action.name)):
        label = ("Target note", "الملاحظة المستهدفة") if target == "note_id" else ("Target event", "الحدث المستهدف")
        fields.append((label[arabic], f"#{args[target]}", "ltr"))
    order = _CONFIRM_FIELDS.get(action.name, ()) if confirmed else _FIELD_ORDER[action.name]
    # Keep future execution fields visible in a review even before a localized label is added.
    if not confirmed:
        order = (*order, *(field for field in args if field not in order and field != TARGET_FIELDS.get(action.name)))
    for field in order:
        value = args[field]
        if value == "" and (confirmed or action.name == "update_event"):
            continue
        label = _FIELDS.get(field, (field, field))[arabic]
        if value == "":
            value = (("Recipient needed before sending", "يلزم عنوان المستلم قبل الإرسال") if field == "to_email"
                     else ("Not set", "غير محدد"))[arabic]
        else:
            value = str(value)
        fields.append((label, value, "ltr" if field in _LTR_FIELDS and args[field] else "auto"))
    items = "".join(
        f'<div><dt>{html.escape(label)}</dt><dd><bdi dir="{direction}">{html.escape(value)}</bdi></dd></div>'
        for label, value, direction in fields
    )
    details = f"<dl>{items}</dl>" if items else ""
    style = "wa-action-card" if not confirmed or details else "wa-action-confirmed-line"
    return f'<section class="{style}"><h4>{html.escape(title)}</h4>{details}</section>'


def action_view_html(status, view, arabic):
    label, message = (item[arabic] for item in _OUTCOMES[status])
    if status == "partial" and not view.confirmed:
        message = ("Some steps are incomplete.", "لم تكتمل بعض الخطوات.")[arabic]
    direction = "rtl" if arabic else "ltr"
    parts = [
        f'<div class="wa-action-view" dir="{direction}">',
        f'<span class="wa-outcome-chip wa-outcome-{status}">{html.escape(label)}</span>',
    ]
    if message:
        parts.append(f'<p class="wa-action-note">{html.escape(message)}</p>')
    parts.extend(f'<p class="wa-action-note">{html.escape(note)}</p>' for note in view.notices)
    if status in {"review", "queued", "running"}:
        parts.extend(_action_card(action, arabic) for action in view.proposed)
    elif status == "cancelled" and view.proposed:
        labels = ("، " if arabic else ", ").join(_ACTIONS[action.name][0][arabic] for action in view.proposed)
        parts.append(f'<p class="wa-action-note">{html.escape(labels)}</p>')
    parts.extend(_action_card(action, arabic, confirmed=True) for action in view.confirmed)
    if view.incomplete:
        items = "".join(
            f"<li>{html.escape(tool_label(name, arabic))} · {html.escape(_INCOMPLETE[state][arabic])}</li>"
            for name, state in view.incomplete if state in _INCOMPLETE
        )
        if items:
            parts.append(f'<ul class="wa-action-incomplete">{items}</ul>')
    if status in {"partial", "failed", "uncertain"} and view.attachment_ready:
        note = (
            "The attachment stayed ready after this request.",
            "بقي المرفق جاهزًا بعد هذا الطلب.",
        )[arabic]
        parts.append(f'<p class="wa-action-note">{html.escape(note)}</p>')
    return "".join((*parts, "</div>"))
