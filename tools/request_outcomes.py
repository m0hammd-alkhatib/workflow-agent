"""Provider-independent request status and localized summaries of verified tool activity."""

from collections import Counter
from dataclasses import dataclass
import re
from unicodedata import bidirectional

from tools.email_tool import EmailDraft
from tools.request_intent import operation_intent
from tools.weather import WeatherReading, weather_message


_TOOL_LABELS = {
    "get_weather": ("Weather lookup", "استعلام الطقس"),
    "save_note": ("Save note", "حفظ ملاحظة"),
    "get_notes": ("Read notes", "قراءة الملاحظات"),
    "update_note": ("Update note", "تعديل ملاحظة"),
    "add_event": ("Add event", "إضافة حدث"),
    "list_events": ("Read events", "قراءة الأحداث"),
    "update_event": ("Update event", "تعديل حدث"),
    "search_notes": ("Search notes", "البحث في الملاحظات"),
    "search_events": ("Search events", "البحث في الأحداث"),
    "draft_email": ("Prepare email draft", "تحضير مسودة بريد"),
    "add_contact": ("Add contact", "إضافة جهة اتصال"),
    "list_contacts": ("Read contacts", "قراءة جهات الاتصال"),
    "get_email_template": ("Read email template", "قراءة قالب بريد"),
}
TOOL_DISPLAY_NAMES = {name: labels[1] for name, labels in _TOOL_LABELS.items()}

_REQUEST_LABELS = {
    "completed": ("Request completed", "اكتمل الطلب"),
    "approved_only": ("Approved changes applied", "نُفّذت العمليات المعتمدة"),
    "partial": ("Request partially completed", "اكتمل الطلب جزئيًا"),
    "confirmed_only": ("Operations confirmed · No final AI reply", "تأكّدت العمليات ولم يتوفّر الرد النهائي"),
    "failed": ("Request failed", "تعذّر إكمال الطلب"),
    "rejected": ("Request blocked", "توقّف الطلب قبل التنفيذ"),
    "uncertain": ("Request outcome uncertain", "نتيجة الطلب غير مؤكّدة"),
    "answered": ("AI response", "ردّ من النموذج"),
    "unverified_claim": ("Operation not verified", "لم يُتحقّق من تنفيذ العملية"),
    "review": ("Review proposed actions · Nothing executed", "راجع العمليات المقترحة · لم تُنفّذ أي عملية"),
    "clarify": ("Clarify the action and required fields", "حدّد العملية والحقول المطلوبة"),
    "unsupported": ("This action is unavailable in chat", "هذه العملية غير متاحة عبر المحادثة"),
    "cancelled": ("Proposal cancelled", "أُلغي الاقتراح"),
}
_STEP_LABELS = {
    "completed": ("Confirmed", "مؤكّدة"),
    "failed": ("Failed", "فاشلة"),
    "blocked": ("Blocked", "لم تبدأ"),
    "unconfirmed": ("Unconfirmed", "غير مؤكّدة"),
    "invalid": ("Invalid arguments", "حقول غير صالحة"),
    "unsupported": ("Unsupported", "غير متاحة"),
    "not_found": ("Record not found", "السجل غير موجود"),
    "lookup_failed": ("Record could not be checked", "تعذّر التحقّق من السجل"),
    "target_mismatch": ("Target differs from the record reference", "الهدف مختلف عن مرجع السجل"),
    "draft_pending": ("An email draft is already pending", "توجد مسودة بريد بانتظار المراجعة"),
    "weather_confirmation": ("City confirmation needed", "يلزم تأكيد المدينة"),
}
_REASONS = {
    "runtime_limit": ("A local execution limit was reached.", "بلغ الطلب حدًا محليًا للتنفيذ."),
    "local_context_limit": ("The local context budget blocked the next model call.", "حجبت ميزانية السياق المحلية استدعاء النموذج التالي."),
    "transport_timeout": ("The model connection timed out.", "انتهت مهلة الاتصال بالنموذج."),
    "request_timeout": ("The model request timed out.", "انتهت مهلة طلب النموذج."),
    "provider_deadline": ("The provider deadline elapsed.", "انتهت المهلة لدى مزوّد النموذج."),
    "rate_limit": ("The provider reached a rate or quota limit.", "بلغ مزوّد النموذج حد السرعة أو الحصة."),
    "invalid_request": ("The model provider rejected the request.", "رفض مزوّد النموذج الطلب."),
    "context_size": ("The model provider rejected the context size.", "رفض مزوّد النموذج حجم السياق."),
    "service_unavailable": ("The model provider is unavailable.", "خدمة مزوّد النموذج غير متاحة."),
    "model_output_limit": ("The model stopped at its output limit. Request a shorter response.", "بلغ النموذج حد الإخراج. اطلب ردًا أو مسودة أقصر."),
}
_FIELD_LABELS = {
    "note_id": ("note ID", "معرّف الملاحظة"),
    "event_id": ("event ID", "معرّف الحدث"),
    "new_content": ("new note text", "النص الجديد للملاحظة"),
    "event_changes": ("at least one event change", "تغيير واحد على الأقل في الحدث"),
}
_EN_VERB = r"(?:created|updated|edited|changed|modified|rescheduled|saved|added|deleted|removed|sent|prepared|drafted)"
_EN_RECORD = r"(?:notes?|events?|contacts?|drafts?|e-?mails?)\b"
_CLAIMS = (
    re.compile(rf"^(?:I(?:['’]ve| have)?\s+(?:successfully\s+)?{_EN_VERB}\b.{{0,60}}{_EN_RECORD}"
               rf"|(?:(?:the|your|a|an)\s+)?{_EN_RECORD}(?:\s+#\d+)?\s+(?:(?:has|have) been|was|were)\s+"
               rf"(?:successfully\s+)?{_EN_VERB}\b"
               rf"|(?:successfully\s+)?{_EN_VERB}\b.{{0,45}}{_EN_RECORD})", re.IGNORECASE),
    re.compile(r"^(?:لقد\s+)?(?:(?:تمّت?|تمت|تم|قمتُ?\s+بـ?)(?:\s+|ـ)"
               r"(?:إنشاء|انشاء|حفظ|تعديل|تحديث|تغيير|إضافة|اضافة|حذف|إرسال|ارسال|تحضير|إعداد)"
               r"|(?:أنشأت|عدّلت|عدلت|حدّثت|حدثت|حفظت|أضفت|حذفت|أرسلت)\b)"
               r".{0,35}(?:الملاحظ|ملاحظ|الحدث|حدث|الموعد|موعد|جهة|المسود|مسود|البريد|بريد)"),
)


def has_execution_claim(text):
    """Catch explicit claims outside recognized operation requests."""
    fence = False
    for line in text.splitlines():
        line = line.strip()
        if line.startswith(("```", "~~~")):
            fence = not fence
        elif not fence and not line.startswith((">", "`", '"', "“", "«")):
            line = line.lstrip("*_#- ")
            for sentence in re.split(r"(?<=[.!؟?])\s+", line):
                if not sentence.endswith(("?", "؟")) and any(pattern.match(sentence) for pattern in _CLAIMS):
                    return True
    return False


def _asks_for_details(reply):
    if reply.lstrip().startswith("[needs-details]"):
        return True
    line = reply.strip()
    return line.endswith(("?", "؟")) and not any(char in line[:-1] for char in "\n.!?؟") and bool(re.match(
        r"(?i)^(?:what|which|when|where|how|could you|can you|would you|ما|ماذا|متى|أي|أين|كيف|هل يمكنك)\b", line
    ))


def prefers_arabic(text):
    for char in text:
        direction = bidirectional(char)
        if direction in {"AL", "L", "R"}:
            return direction == "AL"
    return False


def request_label(status, arabic=False):
    return _REQUEST_LABELS[status][arabic]


def tool_label(name, arabic=False):
    return _TOOL_LABELS.get(name, ("Tool", "أداة"))[arabic]


@dataclass(frozen=True)
class RequestOutcome:
    status: str
    steps: tuple
    confirmed_writes: tuple
    uncertain_write: bool
    final_available: bool
    email_draft: EmailDraft | None
    verified: tuple
    expected: int
    missing_fields: tuple = ()
    weather_results: tuple = ()

    @property
    def can_retry(self):
        return self.status not in {"completed", "approved_only"} and bool(self.confirmed_writes) and not self.uncertain_write

    def execution_fact(self):
        if not self.verified:
            return None
        details = ", ".join(f"{name} #{record_id}" if record_id is not None else name for name, record_id in self.verified)
        return f"Verified application operations ({len(self.verified)}/{self.expected} authorized): {details}."

    def notices(self, arabic=False, category=None):
        lines = []
        if self.status == "approved_only":
            lines.append(("Only the reviewed actions were applied.", "نُفّذت العمليات التي راجعتها فقط.")[arabic])
        if any(state == "draft_pending" for _, state, _ in self.steps):
            lines.append(("Review or dismiss the existing email draft first.", "راجع مسودة البريد الحالية أو ألغِها أولًا.")[arabic])
        if self.status == "clarify" and any(state == "target_mismatch" for _, state, _ in self.steps):
            lines.append(("Which record should be updated?", "أي سجل تريد تعديله؟")[arabic])
        if self.status == "clarify" and self.missing_fields:
            fields = (", " if not arabic else "، ").join(_FIELD_LABELS[field][arabic] for field in self.missing_fields)
            lines.append((f"Please provide {fields}.", f"يرجى تحديد {fields}.")[arabic])
        if self.status == "unverified_claim":
            lines.append((
                "No change was confirmed and no action is available for review. Specify the operation and its details.",
                "لم يتأكّد أي تغيير ولا توجد عملية جاهزة للمراجعة. حدّد العملية وتفاصيلها.",
            )[arabic])
        if any(state == "weather_confirmation" for _, state, _ in self.steps):
            lines.append((
                "No weather lookup was sent for that city. To confirm a location, say “Weather in <city>”.",
                "لم يُرسل استعلام عن طقس تلك المدينة. لتأكيد الموقع، اكتب «الطقس في <المدينة>».",
            )[arabic])
        if self.status in {"confirmed_only", "partial", "failed", "rejected"}:
            states = {state for _, state, write in self.steps if write}
            if not states.intersection({"completed", "reused", "failed", "unconfirmed"}) and not self.confirmed_writes:
                if any(state == "completed" and not write for _, state, write in self.steps):
                    lines.append(("The read completed. No write started.", "اكتملت القراءة، ولم تبدأ أي كتابة.")[arabic])
                elif states or category == "local_context_limit":
                    lines.append(("No write started.", "لم تبدأ أي كتابة.")[arabic])
        if reason := _REASONS.get(category):
            lines.append(reason[arabic])
        lines.extend(self.weather_messages(arabic))
        return lines

    def weather_messages(self, arabic=False):
        result = []
        for item in self.weather_results:
            message = item.text(arabic) if isinstance(item, WeatherReading) else weather_message(item.error_code, arabic)
            if message and message not in result:
                result.append(message)
        return result

    def summary(self, *, arabic=False, attachment=False, attachment_ready=True, category=None, retry_after=None):
        lines = [request_label(self.status, arabic)]
        if self.expected:
            count = f"{len(self.verified)}/{self.expected}"
            lines.append((f"Verified operations · {count}", f"العمليات المؤكّدة · {count}")[arabic])
        if self.status in {"review", "clarify", "unsupported", "answered", "unverified_claim"}:
            return "\n".join((*lines, *self.notices(arabic, category)))
        if not self.expected and not self.final_available and self.status != "confirmed_only":
            lines.append(("A final AI reply could not be generated.", "تعذّر توليد الرد النهائي للمساعد.")[arabic])
        elif self.final_available and self.status not in {"completed", "approved_only"}:
            lines.append((
                "The AI reply was withheld because the tool results were incomplete.",
                "لم يُعرض رد المساعد لأن نتائج الأدوات لم تكتمل.",
            )[arabic])
        for state, label in _STEP_LABELS.items():
            names = [name for name, status, write in self.steps if status == state and not (write and state == "completed")]
            if state == "completed":
                names.extend(self.confirmed_writes if not self.expected else ())
            counts = Counter(tool_label(name, arabic) for name in names)
            if state == "completed" and self.expected:
                items = [
                    f"{tool_label(name, arabic)} #{record_id}" if record_id is not None else tool_label(name, arabic)
                    for name, record_id in self.verified
                ]
                if items:
                    lines.append(f"{label[arabic]} · {', '.join(items)}")
            if counts:
                detail = ", ".join(f"{name} ×{count}" if count > 1 else name for name, count in counts.items())
                lines.append(f"{label[arabic]} · {detail}")
        lines.extend(self.notices(arabic, category))
        if retry_after is not None:
            lines.append((f"Retry after {retry_after:,} seconds.", f"انتظر {retry_after:,} ثانية قبل إعادة المحاولة.")[arabic])
        if attachment and self.confirmed_writes:
            note = (
                "This request included the attachment before the confirmed changes.",
                "شُمِل المرفق في الطلب قبل تنفيذ العمليات المؤكّدة.",
            )[arabic]
            if attachment_ready:
                note += (" It remains Ready.", " لا يزال جاهزًا.")[arabic]
            lines.append(note)
        if self.uncertain_write:
            lines.append((
                "Verify the affected records before submitting this operation again.",
                "تحقّق من السجلات المعنية قبل إعادة إرسال العملية.",
            )[arabic])
        return "\n".join(lines)


def classify_request_outcome(execution, *, reply="", rejected=False, failure_category=None, document_summary=False):
    _, uncertain_write = execution.journal.snapshot()
    steps, draft = execution.tool_outcomes()
    verified = execution.journal.verified(execution.contract)
    writes = tuple(name for name, _ in verified)
    expected = len(execution.contract.operations)
    uncertain_write |= any(write and status == "unconfirmed" for _, status, write in steps)
    states = {status for _, status, _ in steps}
    confirmed = bool(writes) or "completed" in states
    final_available = bool(reply)
    if uncertain_write or "unconfirmed" in states:
        status = "uncertain"
    elif execution.contract.kind == "actionable":
        if expected and len(verified) == expected and not states & {"failed", "blocked"}:
            status = "completed" if execution.contract.request_scope_known else "approved_only"
        else:
            status = "partial" if verified else "failed"
    elif execution.contract.kind in {"ambiguous", "unsupported"}:
        status = "clarify" if execution.contract.kind == "ambiguous" else "unsupported"
    elif execution.proposals():
        status = "review"
    elif failure_category:
        status = "confirmed_only" if confirmed else "failed"
    elif states & {"not_found", "lookup_failed", "draft_pending"}:
        status = "partial" if confirmed else "failed"
    elif states & {"invalid", "target_mismatch"}:
        status = "clarify"
    elif "unsupported" in states:
        status = "unsupported"
    elif states & {"failed", "blocked"}:
        status = "partial" if confirmed else "failed"
    elif "weather_confirmation" in states:
        status = "clarify"
    elif rejected:
        status = "rejected"
    elif document_summary:
        status = "answered" if final_available else "failed"
    elif execution.weather_topic and not execution.weather_results():
        steps += (("get_weather", "weather_confirmation", False),)
        status = "clarify"
    elif (intent := operation_intent(execution.user_text)) == "ambiguous" or (
        _asks_for_details(reply) and (intent == "operation" or reply.lstrip().startswith("[needs-details]"))
    ):
        status = "clarify"
    elif intent == "operation" or reply.lstrip().startswith("[operation]") or (
        has_execution_claim(reply) and not execution.weather_results()
    ):
        status = "unverified_claim"
    elif final_available:
        status = "answered"
    elif confirmed:
        status = "confirmed_only"
    else:
        status = "rejected" if rejected else "failed"
    return RequestOutcome(status, steps, writes, uncertain_write, final_available, draft, verified, expected,
                          execution.missing_fields(), execution.weather_results())
