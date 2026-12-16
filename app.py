import codecs
import hashlib
import io
import os
import logging
import time
import html
from collections import defaultdict, deque
from contextlib import contextmanager
from datetime import date, time as wall_time, timedelta
from itertools import groupby
from threading import Lock
from typing import Literal, NamedTuple
from uuid import uuid4
from zipfile import ZipFile
import streamlit as st
from dotenv import load_dotenv

# File handling utilities
try:
    from PyPDF2 import PdfReader
    HAS_PDF = True
except ImportError:
    HAS_PDF = False

try:
    import docx
    from docx.oxml.ns import qn
    from docx.text.paragraph import Paragraph
    HAS_DOCX = True
except ImportError:
    HAS_DOCX = False

load_dotenv()

# حدود الرفع والإرسال إلى LLM
MAX_UPLOAD_SIZE_MB = 10
MAX_UPLOAD_SIZE_BYTES = MAX_UPLOAD_SIZE_MB * 1024 * 1024
MAX_LLM_FILE_CHARS = 50000
MAX_PDF_PAGES = 100
MAX_DOCX_EXPANDED_BYTES = 50 * 1024 * 1024
MAX_DOCX_MEMBERS = 2048

class Attachment(NamedTuple):
    identity: tuple[str, ...] | None
    name: str
    size: int | None
    status: Literal["ready", "failed", "consumed"]
    text: str | None = None
    error: str | None = None
    limits: tuple[str, ...] = ()
    extracted_chars: int | None = None


class AttachmentExtractionError(ValueError):
    """A safe, user-facing attachment error."""

def _attachment_failure_notice(attachment, arabic):
    if not arabic:
        return attachment.error
    error = attachment.error or ""
    if error.startswith("No extractable text within the PDF limit"):
        return "لا يحتوي ملف PDF على نص قابل للاستخراج ضمن الحد. قد يكون ممسوحًا ضوئيًا. ارفع نسخة ذات نص قابل للتحديد."
    if "encrypted" in error:
        return "ملف PDF مشفّر. ارفع نسخة غير مقفلة."
    if "UTF-8" in error:
        return "تعذّر قراءة ترميز النص. احفظ الملف بصيغة UTF-8 ثم أعد رفعه."
    if error.startswith("Files must be"):
        return "يتجاوز الملف حد الرفع البالغ 10 ميغابايت."
    return "تعذّر استخراج نص قابل للقراءة. استبدل الملف أو أزله قبل إرسال الطلب."



def _read_attachment_bytes(uploaded_file):
    size_error = f"Files must be {MAX_UPLOAD_SIZE_MB} MB or smaller."
    if uploaded_file.size is not None and uploaded_file.size > MAX_UPLOAD_SIZE_BYTES:
        raise AttachmentExtractionError(size_error)
    try:
        file_bytes = uploaded_file.getvalue()
    except Exception:
        raise AttachmentExtractionError("Unable to read the uploaded file. Try uploading it again.") from None
    if len(file_bytes) > MAX_UPLOAD_SIZE_BYTES:
        raise AttachmentExtractionError(size_error)
    return file_bytes


def _collect_attachment_text(chunks):
    """Keep at most the text budget, stopping PDF and DOCX traversal once exceeded."""
    parts = []
    remaining = MAX_LLM_FILE_CHARS
    for chunk in chunks:
        if parts:
            chunk = "\n" + chunk
        parts.append(chunk[:remaining])
        if len(chunk) > remaining:
            return "".join(parts), True
        remaining -= len(chunk)
    return "".join(parts), False


def extract_text_from_uploaded_file(name, file_bytes):
    """Return the extracted text and any limits applied, or raise a safe error."""
    ext = os.path.splitext(name)[1].lower()
    if ext not in {".txt", ".md", ".pdf", ".docx"}:
        raise AttachmentExtractionError("Unsupported file type. Choose PDF, DOCX, TXT, or MD.")
    if not file_bytes:
        raise AttachmentExtractionError("The uploaded file is empty.")

    limits = []
    try:
        if ext in {".txt", ".md"}:
            encoding = "utf-8-sig"
            if file_bytes.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
                encoding = "utf-32"
            elif file_bytes.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
                encoding = "utf-16"
            decoded = file_bytes.decode(encoding)
            if "\x00" in decoded:
                raise AttachmentExtractionError("Invalid text file. Save it as UTF-8 and try again.")
            text, truncated = _collect_attachment_text((decoded,))
        elif ext == ".pdf":
            if not HAS_PDF:
                raise AttachmentExtractionError("PDF extraction is unavailable.")
            reader = PdfReader(io.BytesIO(file_bytes))
            if reader.is_encrypted:
                raise AttachmentExtractionError("This PDF is encrypted. Upload an unlocked copy.")
            page_count = len(reader.pages)
            if page_count > MAX_PDF_PAGES:
                limits.append(f"PDF extraction is limited to the first {MAX_PDF_PAGES} pages.")
            text, truncated = _collect_attachment_text(
                reader.pages[index].extract_text() or "" for index in range(min(page_count, MAX_PDF_PAGES))
            )
        else:
            if not HAS_DOCX:
                raise AttachmentExtractionError("DOCX extraction is unavailable.")
            with ZipFile(io.BytesIO(file_bytes)) as archive:
                members = archive.infolist()
                if len(members) > MAX_DOCX_MEMBERS or sum(member.file_size for member in members) > MAX_DOCX_EXPANDED_BYTES:
                    raise AttachmentExtractionError("This DOCX expands beyond the extraction limit. Split it into smaller documents.")
            document = docx.Document(io.BytesIO(file_bytes))
            text, truncated = _collect_attachment_text(
                Paragraph(element, document).text for element in document.element.body.iter(qn("w:p"))
            )
    except AttachmentExtractionError:
        raise
    except Exception as error:
        if isinstance(error, UnicodeError) and ext in {".txt", ".md"}:
            raise AttachmentExtractionError("Unsupported text encoding. Save the file as UTF-8 and try again.") from None
        raise AttachmentExtractionError(f"Unable to extract text from this {ext[1:].upper()} file. It may be corrupted.") from None

    if truncated:
        limits.append(f"Extraction kept the first {MAX_LLM_FILE_CHARS:,} characters.")
    if not text.strip():
        if ext == ".pdf":
            raise AttachmentExtractionError("No extractable text within the PDF limit. This may be a scanned PDF. Upload a copy with selectable text.")
        raise AttachmentExtractionError("No text found within the extraction limit.")
    return text, tuple(limits)


def handle_uploaded_file(uploaded_file):
    """Apply a selection change. The same upload keeps its previous result and status."""
    if uploaded_file is None:
        st.session_state.pop("attachment", None)
        _clear_document_selection()
        return

    current = st.session_state.get("attachment")
    file_id = getattr(uploaded_file, "file_id", None)
    identity = ("upload", str(file_id)) if file_id is not None else None
    if identity is not None and current and current.identity == identity:
        return

    size = uploaded_file.size
    try:
        file_bytes = _read_attachment_bytes(uploaded_file)
        size = len(file_bytes)
        if identity is None:
            identity = ("content", uploaded_file.name, hashlib.sha256(file_bytes).hexdigest())
            if current and current.identity == identity:
                return
        text, limits = extract_text_from_uploaded_file(uploaded_file.name, file_bytes)
    except AttachmentExtractionError as error:
        attachment = Attachment(identity, uploaded_file.name, size, "failed", error=str(error))
    else:
        attachment = Attachment(identity, uploaded_file.name, size, "ready", text=text, limits=limits,
                                extracted_chars=len(text))
    st.session_state.document_attachment_revision = st.session_state.get("document_attachment_revision", 0) + 1
    _clear_document_selection()
    st.session_state["attachment"] = attachment


_UPLOADER_PREFIX = {"Files": "attachment_uploader", "Chat": "chat_attachment_uploader"}
_ATTACHMENT_TYPES = ("txt", "md") + (("docx",) if HAS_DOCX else ()) + (("pdf",) if HAS_PDF else ())


def _attachment_uploader_key(workspace):
    prefix = _UPLOADER_PREFIX[workspace]
    return f"{prefix}_{st.session_state.get(f'{prefix}_generation', 0)}"


def _reset_attachment_uploader(workspace):
    generation = f"{_UPLOADER_PREFIX[workspace]}_generation"
    st.session_state[generation] = st.session_state.get(generation, 0) + 1


def _on_chat_attachment_menu_change():
    if st.session_state.chat_attachment_menu:
        # The inline preview owns the current display. A fresh picker on open
        # lets users replace it and drops rejected files left in the native menu.
        _reset_attachment_uploader("Chat")


def _on_attachment_selection_change(workspace, widget_key):
    if (
        st.session_state.workspace_page != workspace
        or widget_key != _attachment_uploader_key(workspace)
    ):
        return
    upload = st.session_state.get(widget_key)
    if upload is None:
        # Only the picker that owns the current selection can clear it by
        # removing its native file chip. Both pages also have an explicit clear.
        if st.session_state.get("attachment_owner", "Files") == workspace:
            clear_attachment()
        return
    handle_uploaded_file(upload)
    st.session_state.attachment_owner = workspace
    _reset_attachment_uploader("Chat" if workspace == "Files" else "Files")
    if workspace == "Chat":
        st.session_state.chat_attachment_menu = False


def _clear_document_selection():
    st.session_state.pop("document_excerpt", None)
    st.session_state.pop("document_excerpt_offer", None)


def clear_attachment():
    st.session_state.pop("attachment", None)
    st.session_state.pop("attachment_owner", None)
    _clear_document_selection()
    st.session_state.document_attachment_revision = st.session_state.get("document_attachment_revision", 0) + 1
    for workspace in _UPLOADER_PREFIX:
        _reset_attachment_uploader(workspace)
    st.session_state.chat_attachment_menu = False

from tools import __version__
from tools.agent_errors import agent_feedback, classify_agent_error, log_agent_failure
from tools.action_contracts import ActionContract, parse_user_contract
from tools.agent_shared import AGENT_SYSTEM_PROMPT, MODEL_MAP, build_agent_executor, extract_clean_text, get_agent_tools
from tools.model_registry import DEFAULT_PROVIDER, PROVIDERS, ProviderConfigurationError, missing_key_message, provider_key
from tools.chat_support import safe_chat_markdown
from tools.chat_presentation import ChatActionView, action_view_html, approve_label, markdown_is_arabic
from tools.document_summary import DocumentSummary, document_summary_intent, prepare_document_summary, validated_document_reply
from tools.request_outcomes import (
    TOOL_DISPLAY_NAMES,
    classify_request_outcome,
    has_execution_claim,
    prefers_arabic,
    request_label,
    tool_label,
)
from tools.runtime_safety import (
    ActionIntakeStopped, ActionReviewRequired, Execution, OperationJournal, RuntimeLimits,
    execute_contract, invoke_agent, prepare_contract_review,
)
from tools.request_metrics import (
    ContextBudgetExceeded,
    GroqBudget,
    ModelUsageCollector,
    RequestUsage,
    SessionUsage,
    build_context,
    context_max_chars,
)

from tools.db import (
    DatabaseError,
    create_event_record,
    create_note_record,
    delete_event_record,
    delete_note_record,
    read_event_records,
    read_note_records,
    update_event_record,
    update_note_record,
)
from tools.email_tool import (
    DeliveryResult,
    EmailApproval,
    EmailAttachment,
    EmailValidationError,
    MAX_EMAIL_ATTACHMENT_BYTES,
    MAX_EMAIL_ATTACHMENTS,
    make_email_draft,
)

logger = logging.getLogger(__name__)

# إعدادات الصفحة
st.set_page_config(
    page_title="Workflow Agent",
    page_icon="✦",
    layout="wide",
    initial_sidebar_state="auto"
)

# Older sessions may have stored only a model ID or a Gemini display label.
selection = st.session_state.get("selected_model_id")
selection = MODEL_MAP.get(selection, selection)
provider = st.session_state.get("selected_provider")
if provider not in PROVIDERS:
    provider = next((name for name, spec in PROVIDERS.items() if selection in spec.model_labels), DEFAULT_PROVIDER)
st.session_state.selected_provider = provider
spec = PROVIDERS[provider]
st.session_state.selected_model_id = selection if selection in spec.model_labels else spec.default_model

# تهيئة وضع المظهر (الافتراضي داكن مطابق تماماً للـ Mockup)
if "dark_mode" not in st.session_state:
    st.session_state.dark_mode = True

st.session_state.setdefault("messages", [])
st.session_state.pop("agents_cache", None)
st.session_state.pop("draft_only_agents_cache", None)
st.session_state.pop("chat_agents_cache", None)
if st.session_state.get("cached_agent_instructions") != AGENT_SYSTEM_PROMPT:
    st.session_state["guarded_chat_agents_cache"] = {}
    st.session_state["cached_agent_instructions"] = AGENT_SYSTEM_PROMPT


_PROVIDER_CHAT_KEYS = (
    "messages", "last_tool_activity", "agent_feedback", "agent_feedback_status", "context_notice", "chat_recovery",
    "action_review",
)


def _model_change_allowed(revision):
    return (
        revision == st.session_state.get("model_selector_revision", 0)
        and st.session_state.get("chat_request") is None
    )


def _change_provider(key, revision):
    if not _model_change_allowed(revision):
        return
    state = st.session_state
    selected = state.get(key)
    previous = state.selected_provider
    if selected not in PROVIDERS or selected == previous:
        return
    contexts = state.setdefault("provider_chat_contexts", {})
    contexts[previous] = {name: state.pop(name) for name in _PROVIDER_CHAT_KEYS if name in state}
    state.update(contexts.pop(selected, {}))
    state.setdefault("messages", [])

    models = state.setdefault("provider_selected_models", {})
    models[previous] = state.selected_model_id
    state.selected_provider = selected
    state.selected_model_id = models.get(selected, PROVIDERS[selected].default_model)
    # Retire the old text widget so an unsent prompt cannot cross providers.
    state.chat_input_revision = state.get("chat_input_revision", 0) + 1
    state.model_selector_revision = revision + 1


def _change_model(key, revision):
    if not _model_change_allowed(revision):
        return
    selected = st.session_state.get(key)
    options = PROVIDERS[st.session_state.selected_provider].model_labels
    if selected in options and selected != st.session_state.selected_model_id:
        st.session_state.selected_model_id = selected
        st.session_state.model_selector_revision = revision + 1


def _model_selector(label, key):
    revision = st.session_state.get("model_selector_revision", 0)
    provider = st.session_state.selected_provider
    provider_widget = f"{key}_provider_{revision}"
    model_key = f"{key}_{revision}"
    disabled = st.session_state.get("chat_request") is not None
    providers = list(PROVIDERS)
    st.selectbox(
        "Provider:", providers, index=providers.index(provider), format_func=lambda item: PROVIDERS[item].label,
        key=provider_widget, on_change=_change_provider, args=(provider_widget, revision), disabled=disabled,
    )
    labels = PROVIDERS[provider].model_labels
    models = list(labels)
    st.selectbox(
        label, models, index=models.index(st.session_state.selected_model_id), format_func=labels.__getitem__,
        key=model_key, on_change=_change_model, args=(model_key, revision), disabled=disabled,
    )


def clear_chat():
    st.session_state.messages = []
    st.session_state.last_tool_activity = []
    st.session_state.pop("chat_request", None)
    st.session_state.pop("agent_feedback", None)
    st.session_state.pop("agent_feedback_status", None)
    st.session_state.pop("context_notice", None)
    st.session_state.pop("chat_recovery", None)
    st.session_state.pop("action_review", None)
    st.rerun()


def _session_usage():
    if "token_usage" not in st.session_state:
        st.session_state.token_usage = SessionUsage()
    return st.session_state.token_usage


def _reset_usage():
    st.session_state.token_usage = SessionUsage()


def get_agent(model_id, provider=DEFAULT_PROVIDER, *, document_summary=False):
    agents_cache = st.session_state.setdefault("guarded_chat_agents_cache", {})
    cache_key = (provider, model_id, document_summary)
    if cache_key not in agents_cache:
        agents_cache[cache_key] = build_agent_executor(
            model_id, provider_key(provider), temperature=0.2, provider=provider, document_summary=document_summary,
        )
    return agents_cache[cache_key]


def _short_preview(text, length=40):
    one_line = " ".join((text or "").split())
    return one_line if len(one_line) <= length else one_line[:length] + "..."


_LIST_CACHE_TTL_SECONDS = 60


def _read_cached_records(cache_key, fetch_records):
    cache = st.session_state.get(cache_key)
    now = time.monotonic()
    if isinstance(cache, dict) and "records" in cache and now - cache["ts"] < _LIST_CACHE_TTL_SECONDS:
        return cache["records"]
    records = fetch_records()
    st.session_state[cache_key] = {"records": records, "ts": now}
    return records


def _invalidate_list_cache(*keys):
    for key in keys:
        st.session_state.pop(key, None)


def _read_ui_records(reader, *args):
    try:
        return reader(*args)
    except DatabaseError as error:
        st.error(str(error))
        return None


def _notes_for_ui():
    return _read_ui_records(_read_cached_records, "notes_list_cache", read_note_records)


def _events_for_ui():
    return _read_ui_records(_read_cached_records, "events_list_cache", read_event_records)


def _finish_crud(cache_key, result):
    _invalidate_list_cache(cache_key)
    st.session_state["crud_feedback"] = result
    st.rerun()


def _format_file_size(num_bytes):
    if num_bytes is None:
        return "؟"
    size = float(num_bytes)
    for unit in ["B", "KB", "MB"]:
        if size < 1024 or unit == "MB":
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024

class ChatRequest(NamedTuple):
    message: dict
    model_id: str
    attachment: Attachment | None
    lock: Lock
    journal: OperationJournal
    history: list | None = None
    provider: str = DEFAULT_PROVIDER
    contract: ActionContract = ActionContract()
    review_token: str | None = None
    bind_attachment: bool = True
    document_summary: DocumentSummary | None = None


def _ready_attachment():
    attachment = st.session_state.get("attachment")
    return attachment if attachment and attachment.status == "ready" else None


def _retry_chat_request(request):
    if (
        st.session_state.get("chat_request") is not None
        or st.session_state.get("chat_recovery") is not request
        or st.session_state.selected_provider != request.provider
        or (request.attachment is not None and _ready_attachment() is not request.attachment)
        or request.journal.snapshot()[1]
    ):
        return
    st.session_state.pop("chat_recovery", None)
    st.session_state.pop("agent_feedback", None)
    st.session_state.pop("agent_feedback_status", None)
    request.message["status"] = "queued"
    st.session_state.chat_request = request
    st.session_state.last_tool_activity = [("Request", "running")]


def _resolve_action_review(request, approved):
    state = st.session_state
    if state.get("action_review") is not request or state.get("chat_request") or state.selected_provider != request.provider:
        return
    if approved and request.bind_attachment and _ready_attachment() is not request.attachment:
        return
    state.pop("action_review", None)
    state.pop("agent_feedback", None)
    state.pop("agent_feedback_status", None)
    request.message.setdefault("action_view", ChatActionView(proposed=request.contract.operations))
    if approved:
        request.message["status"] = "queued"
        state.chat_request = request
        state.last_tool_activity = [("Request", "running")]
    else:
        request.message["status"] = "cancelled"
        state.last_tool_activity = [("Request", "cancelled")]


def _queue_chat_request(input_key, revision):
    if revision != st.session_state.get("chat_input_revision", 0) or st.session_state.get("chat_request"):
        return
    prompt = st.session_state.get(input_key)
    if not prompt or not prompt.strip():
        return

    is_action_command = prompt.split(maxsplit=1)[0] in {"/action", "/propose"}
    if attachment := _ready_attachment():
        if intent := document_summary_intent(prompt):
            _queue_document_summary(prompt, attachment, intent)
            return

    arabic = prefers_arabic(prompt)
    if is_action_command:
        arabic = next(
            (turn["arabic"] for turn in reversed(st.session_state.messages) if "arabic" in turn),
            arabic,
        )
    message = {"role": "user", "content": prompt, "status": "queued", "arabic": arabic}
    st.session_state.messages.append(message)
    st.session_state.pop("agent_feedback", None)
    st.session_state.pop("agent_feedback_status", None)
    st.session_state.pop("context_notice", None)
    st.session_state.pop("chat_recovery", None)
    if pending := st.session_state.pop("action_review", None):
        pending.message.setdefault("action_view", ChatActionView(proposed=pending.contract.operations))
        pending.message["status"] = "cancelled"
    model_id = st.session_state.selected_model_id
    provider = st.session_state.selected_provider
    contract = parse_user_contract(
        prompt, {tool.name: tool for tool in get_agent_tools()},
        limit=RuntimeLimits.configured().tool_calls, max_chars=context_max_chars(),
    )
    attachment = st.session_state.get("attachment")
    if contract.kind == "informational" and attachment and attachment.status == "failed":
        reason = _attachment_failure_notice(attachment, arabic)
        instruction = (
            "The request was not sent. Replace or remove the unreadable attachment and submit again.",
            "لم يُرسل الطلب. استبدل المرفق غير القابل للقراءة أو أزله ثم أعد الإرسال.",
        )[arabic]
        message.update(status="rejected", attachment_name=attachment.name,
                       action_view=ChatActionView(notices=(reason, instruction)))
        st.session_state.agent_feedback = f"{reason}\n{instruction}"
        st.session_state.agent_feedback_status = "rejected"
        st.session_state.last_tool_activity = [("Request", "rejected")]
        _session_usage().record(RequestUsage(model_id, "rejected", metadata="not applicable", provider=provider))
        return
    if contract.kind == "informational" and not provider_key(provider):
        message["status"] = "failed"
        message["action_view"] = ChatActionView(notices=((
            "Set up your provider in Advanced Settings, then send the message again.",
            "أعدّ المزوّد في الإعدادات المتقدمة، ثم أرسل الرسالة مرة أخرى.",
        )[arabic],))
        st.session_state["agent_feedback"] = missing_key_message(provider)
        st.session_state.last_tool_activity = [("Request", "failed")]
        _session_usage().record(RequestUsage(model_id, "failed", provider=provider))
        return

    st.session_state.chat_request = ChatRequest(
        message, model_id, _ready_attachment() if contract.kind == "informational" else None,
        Lock(), OperationJournal(), provider=provider, contract=contract,
        bind_attachment=contract.kind == "informational",
    )
    st.session_state.last_tool_activity = [("Request", "running")]


def _document_budget_message(required, limit, unit, arabic):
    units = {"tokens": ("reserved tokens", "رمزًا محجوزًا"), "characters": ("serialized characters", "حرفًا بعد التسلسل")}
    return (
        f"Estimated local cost {required:,} / {limit:,} {units[unit][0]}.",
        f"التكلفة المحلية المقدّرة {required:,} / {limit:,} {units[unit][1]}.",
    )[arabic]


def _request_guidance(category, document, arabic):
    if category in {"configuration", "authentication", "permission", "not_found"}:
        return ("Check your provider connection in Advanced Settings.",
                "تحقّق من اتصال المزوّد في الإعدادات المتقدمة.")[arabic]
    if category in {"transport_timeout", "request_timeout", "provider_deadline",
                    "network_connection", "rate_limit", "service_unavailable", "provider_error", "provider_internal"}:
        return ("Try again in a moment.", "حاول مرة أخرى بعد قليل.")[arabic]
    if category in {"local_context_limit", "context_size"}:
        if document:
            return ("Select a shorter excerpt or open Advanced Settings to review your options.",
                    "اختر مقتطفًا أقصر أو افتح الإعدادات المتقدمة لمراجعة الخيارات.")[arabic]
        return ("Shorten your message or remove the attachment and try again.",
                "اختصر رسالتك أو أزل المرفق ثم حاول مجددًا.")[arabic]
    return None


def _process_chat_request(request):
    with request.lock:
        if st.session_state.get("chat_request") is not request or request.message["status"] != "queued":
            return False
        request.message["status"] = "running"
        usage_session = _session_usage()

    started_at = time.monotonic()
    usage = ModelUsageCollector()
    reply = ""
    feedback = None
    failure = None
    rejected = False
    history = request.history
    omitted = 0
    execution = Execution(request.journal, provider=request.provider, contract=request.contract)
    execution.draft_available = st.session_state.get("email_draft") is None
    document = request.document_summary
    arabic = request.message.get("arabic", prefers_arabic(request.message["content"]))
    try:
        if document:
            required, limit, unit = document.budget(request.provider)
            if required > limit:
                raise ContextBudgetExceeded(_document_budget_message(required, limit, unit, arabic))
            if not provider_key(request.provider):
                raise ProviderConfigurationError(missing_key_message(request.provider))
            with st.spinner(("Summarizing document...", "جارٍ تلخيص المستند...")[arabic]):
                agent = get_agent(request.model_id, request.provider, document_summary=True)
                response = invoke_agent(agent, [document.user_message], execution, callbacks=(usage,))
                reply = validated_document_reply(response, document)
        elif request.contract.kind == "informational":
            previous_user_text = ""
            for turn in st.session_state.messages:
                if turn is request.message:
                    break
                if turn["role"] == "user":
                    previous_user_text = turn["content"] if not turn.get("document_summary") else ""
            history, omitted = build_context(
                st.session_state.messages, request.message, request.attachment.text if request.attachment else None,
                groq_budget=execution.groq_budget, system_prompt=AGENT_SYSTEM_PROMPT,
            )
            with st.spinner("Processing request..."):
                agent = get_agent(request.model_id, request.provider)
                response = invoke_agent(agent, history, execution, callbacks=(usage,), previous_user_text=previous_user_text)
                reply = extract_clean_text(response, default="", user_text=request.message["content"])
        elif request.contract.kind == "actionable":
            with st.spinner("Applying approved actions..."):
                execute_contract(execution)
        elif request.contract.kind == "proposal":
            prepare_contract_review(execution)
    except (ActionReviewRequired, ActionIntakeStopped):
        pass
    except ContextBudgetExceeded as error:
        rejected = True
        feedback = str(error)
    except Exception as error:
        failure = classify_agent_error(error)
        log_agent_failure(logger, "Streamlit", failure, request.provider, request.model_id, time.monotonic() - started_at)
        feedback = agent_feedback(error, failure, request.provider)
    finally:
        category = "local_context_limit" if rejected else failure.category if failure else None
        outcome = classify_request_outcome(
            execution, reply=reply, rejected=rejected, failure_category=failure.category if failure else None,
            document_summary=bool(document),
        )
        status = outcome.status
        if request.contract.kind == "informational":
            usage_session.record(usage.result(
                request.model_id, status, provider=request.provider,
                estimated_budget_tokens=execution.estimated_budget_tokens,
            ))
        else:
            usage_session.record(RequestUsage(request.model_id, status, metadata="not applicable", provider=request.provider))
        if not document:
            _invalidate_list_cache("notes_list_cache", "events_list_cache")
        if st.session_state.get("chat_request") is request:
            if trimmed := omitted + execution.trimmed_history:
                st.session_state.context_notice = f"Older conversation history trimmed ({trimmed} messages) for the context budget."
            request.message["status"] = status
            record_ids = defaultdict(deque)
            for name, record_id in outcome.verified:
                record_ids[name].append(record_id)
            tools = []
            for name, state, _ in outcome.steps:
                label = tool_label(name, arabic=arabic)
                if state in {"completed", "reused"} and record_ids[name]:
                    if (record_id := record_ids[name].popleft()) is not None:
                        label = f"{label} #{record_id}"
                tools.append((label, state))
            st.session_state.last_tool_activity = tools + [("Request", status)]
            if outcome.email_draft and _set_email_draft(outcome.email_draft, origin=request.message, provider=request.provider):
                st.session_state.last_tool_activity.append(("Email draft", "pending"))
            if fact := outcome.execution_fact():
                request.message["execution_fact"] = fact
            succeeded = status in {"completed", "approved_only", "answered"}
            if request.attachment and (succeeded or outcome.confirmed_writes):
                request.message["attachment_name"] = request.attachment.name
            if succeeded and request.attachment and st.session_state.get("attachment") is request.attachment:
                st.session_state.attachment = request.attachment._replace(status="consumed", text=None)
                _clear_document_selection()
            elif document and category == "local_context_limit":
                st.session_state.document_excerpt_offer = True
            if status == "answered":
                weather = outcome.weather_messages(arabic)
                st.session_state.messages.append({
                    "role": "assistant", "content": "\n\n".join(weather) if weather else reply,
                    **({"document_summary": document.scope, "unverified_reply": False} if document else {}),
                })
            else:
                confirmed = tuple(
                    operation for operation in request.contract.operations
                    if request.journal.verified(ActionContract("actionable", (operation,)))
                )
                prior_view = request.message.get("action_view")
                proposals = execution.proposals() if status == "review" else prior_view.proposed if prior_view else ()
                notices = outcome.notices(arabic, category)
                if guidance := _request_guidance(category, document, arabic):
                    notices.append(guidance)
                if status == "failed" and not failure and not outcome.steps and not reply:
                    notices.append((
                        "The summary was incomplete or its paragraph references could not be validated. The attachment is ready to use again.",
                        "الملخص غير مكتمل أو تعذّر التحقق من مراجع فقراته. المرفق جاهز لإعادة المحاولة.",
                    )[arabic] if document else (
                        "The assistant returned no usable reply. Try again with more detail.",
                        "لم يُرجع المساعد ردًا قابلًا للاستخدام. أعد المحاولة مع تفاصيل إضافية.",
                    )[arabic])
                request.message["action_view"] = ChatActionView(
                    proposed=proposals, confirmed=confirmed,
                    incomplete=tuple((name, state) for name, state, _ in outcome.steps if state in {
                        "failed", "blocked", "unconfirmed", "invalid", "not_found", "lookup_failed", "target_mismatch",
                        "draft_pending", "weather_confirmation",
                    }),
                    attachment_ready=request.attachment is not None and _ready_attachment() is request.attachment,
                    notices=tuple(notices),
                )
            if not succeeded:
                summary = outcome.summary(
                    arabic=arabic, attachment=bool(request.attachment),
                    attachment_ready=_ready_attachment() is request.attachment,
                    category=category,
                    retry_after=failure.retry_after if failure else None,
                )
                if feedback and (category == "local_context_limit" or not outcome.steps and not outcome.confirmed_writes):
                    summary += f"\n{feedback}"
                st.session_state.agent_feedback = summary
                st.session_state.agent_feedback_status = status
                if outcome.can_retry:
                    st.session_state.chat_recovery = request._replace(history=history)
                if status == "review":
                    st.session_state.action_review = request._replace(
                        contract=ActionContract(
                            "actionable", proposals, request_scope_known=request.contract.kind != "informational",
                        ), review_token=uuid4().hex,
                    )
            st.session_state.pop("chat_request", None)
    return True


def _prefill_chat_prompt(prompt):
    if not st.session_state.messages and st.session_state.get("chat_request") is None:
        revision = st.session_state.get("chat_input_revision", 0)
        # Streamlit inserts this text without triggering the chat input's submit callback.
        st.session_state[f"chat_prompt_{revision}"] = prompt


def render_chat_welcome():
    with st.container(key="wa_chat_welcome", gap="small"):
        st.html(
            '<div class="wa-chat-welcome">'
            '<div class="wa-agent-avatar" aria-hidden="true"><span class="wa-robot-icon"></span></div>'
            '<h3>How can I help you today?</h3>'
            '<p>Manage your notes, events, and documents.</p></div>'
        )
        with st.container(horizontal=True, horizontal_alignment="center", gap="xxsmall"):
            for label in (
                "Show today's events",
                "Create a note",
                "Find an upcoming event",
            ):
                st.button(label, on_click=_prefill_chat_prompt, args=(f"{label}.",))


@contextmanager
def _assistant_bubble(key, arabic):
    direction = "rtl" if arabic else "ltr"
    with st.container(key=f"wa_agent_message_{key}"):
        st.html('<div class="wa-agent-avatar"><span class="wa-robot-icon"></span></div>')
        with st.container(key=f"wa_agent_bubble_{direction}_{key}"):
            yield


def _render_action_outcome(index, message, view, arabic):
    status = message["status"]
    with _assistant_bubble(f"outcome_{index}", arabic):
        st.html(action_view_html(status, view, arabic))
        if st.session_state.get("email_draft_origin") is message and st.session_state.get("email_draft"):
            if st.button(("Review email draft", "مراجعة مسودة البريد")[arabic], key="chat_email_draft"):
                open_email_dialog()
        if (review := st.session_state.get("action_review")) and review.message is message and status == "review":
            attachment_changed = review.bind_attachment and _ready_attachment() is not review.attachment
            with st.container(key=f"wa_action_controls_{index}", horizontal=True, gap="small",
                              horizontal_alignment="right" if arabic else "left"):
                st.button(
                    approve_label(review.contract.operations, arabic), type="primary",
                    key=f"approve_action_review_{review.review_token}", on_click=_resolve_action_review,
                    args=(review, True), disabled=attachment_changed,
                )
                st.button(
                    ("Cancel proposal", "إلغاء الاقتراح")[arabic],
                    key=f"cancel_action_review_{review.review_token}", on_click=_resolve_action_review, args=(review, False),
                )
            if attachment_changed:
                st.caption((
                    "The attachment changed. Cancel and submit the request again.",
                    "تغيّر المرفق. ألغِ الاقتراح ثم أعد إرسال الطلب.",
                )[arabic])
        if (recovery := st.session_state.get("chat_recovery")) and recovery.message is message and status == "partial":
            if recovery.attachment is None or _ready_attachment() is recovery.attachment:
                with st.container(key=f"wa_action_controls_retry_{index}", horizontal=True,
                                  horizontal_alignment="right" if arabic else "left"):
                    st.button(
                        ("Retry unfinished steps", "إعادة محاولة الخطوات المتبقية")[arabic],
                        key="retry_chat_request", on_click=_retry_chat_request, args=(recovery,),
                    )
            else:
                st.caption((
                    "Retry is unavailable because the attachment changed.",
                    "لا تتاح إعادة المحاولة لأن المرفق تغيّر.",
                )[arabic])


def render_chat_messages():
    with st.container(key="wa_chat_history"):
        if not st.session_state.messages:
            render_chat_welcome()

        for index, message in enumerate(st.session_state.messages):
            text = message.get("content", "")
            if message.get("role") == "user":
                attachment_label = ""
                sent_file = message.get("attachment_name")
                if sent_file:
                    attachment_label = f'<br><small dir="auto">📎 {html.escape(sent_file)}</small>'
                status = message.get("status")
                safe_text = html.escape(text).replace("\n", "<br>")
                st.html(
                    '<div class="wa-user-msg-row"><div class="wa-user-bubble" dir="auto">'
                    f'{safe_text}{attachment_label}</div></div>'
                )
                view = message.get("action_view")
                if view is None and status == "review":
                    review = st.session_state.get("action_review")
                    if review and review.message is message:
                        view = ChatActionView(proposed=review.contract.operations)
                if view is not None:
                    _render_action_outcome(index, message, view, message.get("arabic", prefers_arabic(text)))
            else:
                arabic = markdown_is_arabic(text)
                with _assistant_bubble(index, arabic):
                    if scope := message.get("document_summary"):
                        st.caption(scope.coverage(arabic))
                        if scope.extraction_limited:
                            st.caption(("Extraction was limited. Coverage refers to the extracted portion.",
                                        "كان الاستخراج محدودًا. التغطية تخص الجزء المستخرج.")[arabic])
                    if message.get("unverified_reply", True) and has_execution_claim(text):
                        st.html(action_view_html("unverified_claim", ChatActionView(), arabic))
                    else:
                        st.markdown(safe_chat_markdown(text), unsafe_allow_html=False)


_ACTIVITY_MARKS = {
    "running": "…",
    "completed": "✓",
    "approved_only": "✓",
    "failed": "!",
    "pending": "◷",
    "unconfirmed": "?",
    "partial": "◐",
    "confirmed_only": "◐",
    "uncertain": "?",
    "blocked": "■",
    "reused": "✓",
    "answered": "·",
    "unverified_claim": "?",
    "not_found": "!",
    "lookup_failed": "!",
    "draft_pending": "◷",
    "target_mismatch": "?",
    "weather_confirmation": "?",
    "rejected": "■",
    "review": "◷",
    "clarify": "?",
    "unsupported": "■",
    "cancelled": "■",
    "invalid": "!",
}
_ACTIVITY_LABELS = {
    "running": "Running",
    "completed": "Completed",
    "approved_only": "Approved changes applied",
    "failed": "Failed",
    "pending": "Pending approval",
    "unconfirmed": "Outcome unconfirmed",
    "partial": "Partially completed",
    "confirmed_only": "Operations confirmed · No final AI reply",
    "uncertain": "Outcome uncertain",
    "blocked": "Blocked before execution",
    "reused": "Already confirmed · No repeat",
    "answered": "AI response",
    "unverified_claim": "Operation not verified",
    "weather_confirmation": "City confirmation needed",
    "not_found": "Record not found",
    "lookup_failed": "Record could not be checked",
    "draft_pending": "An email draft is already pending",
    "target_mismatch": "Target differs from the record reference",
    "rejected": "Blocked before execution",
    "review": "Proposal awaits approval",
    "clarify": "Clarification required",
    "unsupported": "Unsupported action",
    "cancelled": "Proposal cancelled",
    "invalid": "Invalid arguments",
}


def render_chat_activity(*, technical=False):
    steps = list(st.session_state.get("last_tool_activity") or [])
    if not technical:
        steps = [(label, status) for label, status in steps if label in {"Request", "Email draft"}]
    if not steps:
        st.caption("No tool activity yet.")
        return

    markup = ['<div class="wa-activity-box">']
    for index, (label, status) in enumerate(steps):
        # Old sessions stored completion as a boolean.
        if isinstance(status, bool):
            status = "unconfirmed" if status else "failed"
        name, separator, record_id = label.rpartition(" #")
        if separator and record_id.isascii() and record_id.isdecimal():
            display_label = f'<bdi dir="auto">{html.escape(name)}</bdi> <bdi dir="ltr">#{record_id}</bdi>'
        else:
            display_label = f'<bdi dir="auto">{html.escape(label)}</bdi>'
        markup.append(
            f'<div class="wa-activity-step wa-activity-{status}">'
            f'<div class="wa-activity-icon" aria-hidden="true">{_ACTIVITY_MARKS[status]}</div>'
            f'<div dir="ltr">{display_label} · {_ACTIVITY_LABELS[status]}</div></div>'
        )
        if index < len(steps) - 1:
            markup.append('<div class="wa-activity-line"></div>')
    markup.append("</div>")
    st.html("".join(markup))


# ==========================================
# CSS Styling (Mockup Design Specification)
# ==========================================
BASE_CSS = """
/* Shared layout and component styles. Theme blocks only set color tokens. */
.stApp,
[data-testid="stMain"],
[data-testid="stHeader"] {
    background: var(--wa-bg);
    color: var(--wa-text);
}

.st-key-wa_token_usage [data-testid="stCaptionContainer"] { opacity: 1; }
.st-key-wa_token_usage [data-testid="stCaptionContainer"] p { color: var(--wa-muted); }

[data-testid="stHeader"] { height: 2.5rem; }
[data-testid="stHeader"] [data-testid="stToolbar"]:not(:has([data-testid="stExpandSidebarButton"])) {
    display: none;
}
[data-testid="stHeader"] [data-testid="stToolbar"]:has([data-testid="stExpandSidebarButton"]) {
    visibility: hidden;
    pointer-events: none;
}
[data-testid="stExpandSidebarButton"] {
    visibility: visible;
    pointer-events: auto;
}
[data-testid="stExpandSidebarButton"],
[data-testid="stSidebarCollapseButton"] button {
    color: var(--wa-text);
}
:is([data-testid="stExpandSidebarButton"], [data-testid="stSidebarCollapseButton"] button)
    :is(svg, [data-testid="stIconMaterial"]) {
    color: var(--wa-text);
}

[data-testid="stMainBlockContainer"] {
    max-width: 1680px;
    padding: 3.15rem clamp(18px, 2vw, 34px) 2rem;
}

.st-key-wa_workspace [data-testid="stHorizontalBlock"] > [data-testid="stColumn"] {
    min-width: 0;
}

:is(.st-key-wa_chat_panel, .st-key-wa_activity_panel, .st-key-wa_notes_panel,
    .st-key-wa_events_panel, .st-key-wa_overview_panel, .st-key-wa_files_panel, [class*="st-key-wa_manager_"]) {
    min-width: 0;
    box-sizing: border-box;
    background: var(--wa-panel);
    border: 1px solid var(--wa-border);
    border-radius: 14px;
    padding: 12px 15px;
    gap: .55rem;
}
.st-key-wa_workspace [data-testid="stPopoverButton"] {
    min-height: 32px;
    padding: 3px 7px;
}
.st-key-wa_workspace [data-testid="stColumn"] > [data-testid="stVerticalBlock"] {
    gap: .75rem;
}

.wa-page-title {
    margin: 0;
    padding: 0;
    font-size: clamp(1.55rem, 2.3vw, 2rem);
    line-height: 1.2;
    letter-spacing: -.035em;
    color: var(--wa-text);
}
.wa-page-description {
    margin: 4px 0 0;
    font-size: .88rem;
    color: var(--wa-muted);
}
.wa-card-title {
    margin: 0;
    padding: 0;
    font-size: 1.04rem;
    font-weight: 650;
    letter-spacing: -.012em;
    color: var(--wa-text);
}
.st-key-wa_workspace [data-testid="stCaptionContainer"] {
    color: var(--wa-muted);
}

.st-key-wa_chat_history {
    gap: .65rem;
    min-width: 0;
    padding-block: 2px 6px;
}
.st-key-wa_chat_history > * { flex-shrink: 0; }
.st-key-wa_chat_history:has(.st-key-wa_chat_welcome) {
    justify-content: safe center;
    min-height: clamp(12rem, 29svh, 17rem);
}
.st-key-wa_chat_welcome {
    padding: .85rem .25rem;
}
.wa-chat-welcome {
    display: grid;
    justify-items: center;
    gap: .42rem;
    text-align: center;
}
.wa-chat-welcome .wa-agent-avatar {
    width: 42px;
    height: 42px;
    border-radius: 12px;
    margin-bottom: .2rem;
}
.wa-chat-welcome h3 {
    margin: 0;
    padding: 0;
    font-size: clamp(1.25rem, 2.2vw, 1.65rem);
    font-weight: 650;
    line-height: 1.2;
    letter-spacing: -.025em;
    color: var(--wa-text);
}
.wa-chat-welcome p {
    margin: 0;
    color: var(--wa-muted);
    font-size: .88rem;
}
.st-key-wa_chat_welcome button {
    min-height: 2.75rem;
    max-width: 100%;
    padding: .3rem .62rem;
    border: 1px solid var(--wa-strong-border);
    border-radius: 8px;
    background: var(--wa-subtle);
    color: var(--wa-text);
    font-size: .82rem;
    white-space: normal;
}
.st-key-wa_chat_welcome button:hover {
    border-color: var(--wa-accent);
    color: var(--wa-accent);
}

@media (min-width: 821px) and (min-height: 600px) {
    .st-key-wa_chat_panel {
        --wa-chat-height: clamp(25rem, calc(100svh - 12rem), 46rem);
        height: var(--wa-chat-height);
        min-height: var(--wa-chat-height);
    }
    .st-key-wa_chat_panel > [data-testid="stLayoutWrapper"]:has(> .st-key-wa_chat_history),
    .st-key-wa_chat_history {
        flex: 1 1 0;
        min-height: 0;
    }
    .st-key-wa_chat_history {
        padding-inline: 4px;
        overflow-y: auto;
        scrollbar-gutter: stable;
        scrollbar-color: var(--wa-strong-border) transparent;
    }
    .st-key-wa_chat_history:has(.st-key-wa_chat_welcome) { min-height: 0; }
}
.wa-user-msg-row {
    display: flex;
    justify-content: flex-end;
}
.wa-user-bubble,
[class*="st-key-wa_agent_bubble_"] {
    min-width: 0;
    box-sizing: border-box;
    padding: 9px 13px;
    overflow-wrap: anywhere;
    unicode-bidi: plaintext;
    text-align: start;
    line-height: 1.52;
    font-size: .94rem;
}
.wa-user-bubble {
    max-width: 87%;
    background: var(--wa-user-bg);
    color: var(--wa-user-text);
    border: 1px solid var(--wa-user-border);
    border-radius: 14px 14px 5px 14px;
}
.wa-user-bubble small {
    display: inline-block;
    unicode-bidi: isolate;
}
[class*="st-key-wa_agent_message_"] {
    position: relative;
    padding-left: 38px;
    gap: 0;
}
[class*="st-key-wa_agent_message_"] [data-testid="stElementContainer"]:has(.wa-agent-avatar) {
    position: absolute;
    width: fit-content;
    left: 0;
    top: 0;
}
[class*="st-key-wa_agent_bubble_"] {
    align-self: flex-start;
    width: fit-content;
    max-width: 94%;
    color: var(--wa-assistant-text);
    background: var(--wa-assistant-bg);
    border: 1px solid var(--wa-assistant-border);
    border-radius: 14px 14px 14px 5px;
}
[class*="st-key-wa_agent_bubble_"] [data-testid="stMarkdownContainer"] {
    /* Streamlit offsets Markdown's default end spacing with a negative margin.
       The last child already has no end margin here, so keep the content in the bubble's box. */
    margin-bottom: 0;
    color: inherit;
    overflow-wrap: anywhere;
}
[class*="st-key-wa_agent_bubble_rtl_"] [data-testid="stMarkdownContainer"] {
    direction: rtl;
    unicode-bidi: isolate;
}
[class*="st-key-wa_agent_bubble_rtl_"] [data-testid="stMarkdownContainer"] :is(ul, ol) {
    padding-inline-start: 1.25rem;
    padding-inline-end: 0;
}
[class*="st-key-wa_agent_bubble_"] [data-testid="stMarkdownContainer"] :is(p, li, h1, h2, h3, h4, h5, h6, th, td) {
    unicode-bidi: plaintext;
    text-align: start;
    color: inherit;
}
[class*="st-key-wa_agent_bubble_"] [data-testid="stMarkdownContainer"] :is(h1, h2, h3) {
    font-size: 1.08rem;
    line-height: 1.35;
    padding-top: .15rem;
    padding-bottom: .3rem;
}
[class*="st-key-wa_agent_bubble_"] [data-testid="stMarkdownContainer"] :is(pre, code) {
    direction: ltr;
    unicode-bidi: isolate;
    text-align: left;
}
[class*="st-key-wa_agent_bubble_"] [data-testid="stMarkdownContainer"] pre {
    max-width: 100%;
    overflow-x: auto;
}
[class*="st-key-wa_agent_bubble_"] [data-testid="stMarkdownContainer"] a {
    color: var(--wa-accent);
    unicode-bidi: isolate;
}
[class*="st-key-wa_agent_bubble_"] [data-testid="stMarkdownContainer"] > :last-child {
    margin-bottom: 0;
}

.wa-action-view {
    display: grid;
    justify-items: start;
    gap: .45rem;
    min-width: 0;
    max-width: 100%;
    text-align: start;
}
.wa-outcome-chip {
    display: inline-block;
    padding: .1rem .48rem;
    border: 1px solid currentColor;
    border-radius: 999px;
    color: var(--wa-muted);
    font-size: .77rem;
    font-weight: 650;
    line-height: 1.45;
}
:is(.wa-outcome-completed, .wa-outcome-approved_only) { color: var(--wa-ok); }
:is(.wa-outcome-review, .wa-outcome-partial, .wa-outcome-uncertain, .wa-outcome-confirmed_only, .wa-outcome-unverified_claim) {
    color: var(--wa-warning);
}
:is(.wa-outcome-failed, .wa-outcome-rejected) { color: var(--wa-danger); }
.wa-action-note,
.wa-action-incomplete {
    margin: 0;
    color: var(--wa-muted);
    font-size: .86rem;
}
.wa-action-incomplete { padding-inline-start: 1.25rem; }
.wa-action-card {
    display: grid;
    gap: .3rem;
    box-sizing: border-box;
    width: 100%;
    min-width: 0;
    padding: .55rem .65rem;
    background: var(--wa-panel);
    border: 1px solid var(--wa-border);
    border-radius: .6rem;
}
.wa-action-view h4 { margin: 0; padding: 0; color: inherit; font-size: .94rem; line-height: 1.4; }
.wa-action-card dl { display: grid; gap: .25rem; margin: 0; }
.wa-action-card dt { color: var(--wa-muted); font-size: .77rem; font-weight: 650; }
.wa-action-card dd {
    margin: 0;
    text-align: start;
    unicode-bidi: isolate;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
}
[class*="st-key-wa_agent_bubble_"]:has(.wa-action-card) {
    width: min(100%, 34rem);
}
[class*="st-key-wa_agent_bubble_"] [class*="st-key-wa_action_controls_"] button {
    min-height: 44px;
    white-space: normal;
}
[class*="st-key-wa_action_controls_"] [data-testid="stBaseButton-primary"]:not(:disabled) {
    background: var(--wa-send);
    border-color: var(--wa-send);
    color: var(--wa-send-text);
}
[class*="st-key-wa_action_controls_"] [data-testid="stBaseButton-secondary"]:not(:disabled) {
    background: var(--wa-panel);
    border-color: var(--wa-strong-border);
    color: var(--wa-text);
}
[class*="st-key-wa_agent_bubble_"] [class*="st-key-wa_action_controls_"] button:focus-visible {
    outline: 2px solid var(--wa-accent);
    outline-offset: 2px;
}
.st-key-wa_activity_panel [data-testid="stText"] {
    white-space: pre-wrap;
    overflow-wrap: anywhere;
}

.wa-agent-avatar {
    width: 28px;
    height: 28px;
    border-radius: 8px;
    display: grid;
    place-items: center;
    flex-shrink: 0;
    background: var(--wa-accent-bg);
    border: 1px solid var(--wa-accent-border);
    color: var(--wa-accent);
}
.wa-robot-icon {
    position: relative;
    display: block;
    width: 16px;
    height: 12px;
    border: 1.5px solid currentColor;
    border-radius: 4px;
}
.wa-robot-icon::before {
    content: "";
    position: absolute;
    inset: 3px auto auto 3px;
    width: 2px;
    height: 2px;
    background: currentColor;
    border-radius: 50%;
    box-shadow: 5px 0 0 currentColor;
}
.wa-robot-icon::after {
    content: "";
    position: absolute;
    inset: -4px auto auto calc(50% - 1px);
    width: 2px;
    height: 3px;
    background: currentColor;
}

.wa-activity-box { display: flex; flex-direction: column; }
.wa-activity-step {
    display: flex;
    align-items: center;
    gap: 9px;
    font-size: .84rem;
    color: var(--wa-text);
}
.wa-activity-icon {
    display: grid;
    place-items: center;
    width: 18px;
    height: 18px;
    flex: 0 0 18px;
    border: 1px solid currentColor;
    border-radius: 50%;
    color: var(--wa-ok);
    font-size: .72rem;
    line-height: 1;
}
.wa-activity-line {
    height: 8px;
    width: 1px;
    margin: 1px 0 1px 8px;
    background: var(--wa-strong-border);
}
:is(.wa-activity-running, .wa-activity-pending, .wa-activity-unconfirmed, .wa-activity-partial,
    .wa-activity-confirmed_only, .wa-activity-uncertain, .wa-activity-blocked, .wa-activity-unverified_claim) .wa-activity-icon {
    color: var(--wa-warning);
}
:is(.wa-activity-failed, .wa-activity-not_found, .wa-activity-lookup_failed) .wa-activity-icon { color: var(--wa-danger); }

.wa-preview-list { display: grid; gap: 6px; margin-bottom: 8px; }
.wa-preview-row {
    display: grid;
    grid-template-columns: 31px minmax(0, 1fr);
    align-items: start;
    gap: 9px;
    padding: 7px 8px;
    border: 1px solid var(--wa-border);
    border-radius: 9px;
    background: var(--wa-subtle);
}
.wa-preview-icon {
    display: grid;
    place-items: center;
    height: 30px;
    border-radius: 7px;
    background: var(--wa-accent-bg);
    color: var(--wa-accent);
}
.wa-preview-title {
    font-weight: 600;
    font-size: .86rem;
    line-height: 1.36;
    color: var(--wa-text);
    overflow-wrap: anywhere;
    text-align: start;
}
.wa-preview-detail {
    margin-top: 3px;
    color: var(--wa-muted);
    font-size: .8rem;
    line-height: 1.36;
    overflow-wrap: anywhere;
    text-align: start;
}
.wa-file-status {
    display: inline-block;
    margin-top: 5px;
    padding: 1px 6px;
    border: 1px solid currentColor;
    border-radius: 5px;
    color: var(--wa-muted);
    font-size: .72rem;
}
.wa-file-ready { color: var(--wa-ok); }
.wa-file-failed { color: var(--wa-danger); }
.st-key-wa_composer {
    padding: 5px 6px;
    border: 1px solid var(--wa-strong-border);
    border-radius: 11px;
    background: var(--wa-subtle);
}
[data-testid="stMain"]:has(.st-key-wa_chat_panel) { scrollbar-gutter: stable; }
.st-key-wa_composer:focus-within { border-color: var(--wa-accent); }
.wa-composer-file {
    display: grid;
    grid-template-columns: 28px minmax(0, 1fr);
    align-items: center;
    gap: 8px;
    padding: 4px 7px;
    margin-bottom: 5px;
    border: 1px solid var(--wa-border);
    border-radius: 9px;
    background: var(--wa-panel);
}
.wa-composer-file .wa-preview-icon { height: 28px; }
.wa-composer-file-meta {
    display: flex;
    flex-wrap: wrap;
    gap: 2px 9px;
    margin-top: 2px;
    color: var(--wa-muted);
    font-size: .76rem;
}
.wa-composer-file-meta span + span { font-weight: 600; }
.st-key-wa_document_actions_rtl { direction: rtl; }
:is(.st-key-wa_document_actions_rtl, .st-key-wa_document_actions_ltr) :is(button, [data-testid="stPopoverButton"]) {
    min-height: 44px;
    border-radius: 16px;
}
[data-testid="stPopoverBody"]:has([class*="st-key-chat_attachment_uploader_"]) {
    width: 176px;
    max-width: calc(100dvw - 16px);
    padding: 8px;
    border-color: var(--wa-strong-border);
}
[data-testid="stPopoverBody"] [class*="st-key-chat_attachment_uploader_"] [data-testid="stFileUploaderDropzone"] {
    min-height: 0;
    padding: 0;
    border: 0;
    background: transparent;
}
[class*="st-key-chat_attachment_uploader_"] [data-testid="stFileUploaderDropzone"] button {
    width: 100%;
    min-height: 44px;
    justify-content: center;
}
[class*="st-key-chat_attachment_uploader_"] [data-testid="stFileUploaderDropzoneInstructions"] {
    display: none;
}
.st-key-wa_composer :is(button, [data-testid="stPopoverButton"]):focus-visible,
[class*="st-key-document_picker_"] :is(button, input, [role="combobox"]):focus-visible {
    outline: 2px solid var(--wa-accent);
    outline-offset: 1px;
}
.wa-source-preview {
    padding: 8px 10px;
    border: 1px solid var(--wa-border);
    border-radius: 8px;
    background: var(--wa-subtle);
    color: var(--wa-text);
    font-size: .85rem;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
}
.st-key-wa_manager_settings [data-testid="stExpander"] details {
    border-color: var(--wa-strong-border);
}
.st-key-wa_manager_settings [data-testid="stExpander"] summary {
    background: var(--wa-subtle);
    color: var(--wa-text);
}
.st-key-wa_manager_settings [data-testid="stCaptionContainer"],
[data-testid="stPopoverBody"]:has(.wa-source-preview) [data-testid="stCaptionContainer"] {
    color: var(--wa-muted);
    opacity: 1;
}
[class*="st-key-wa_agent_bubble_"] [data-testid="stCaptionContainer"] { opacity: 1; }
[class*="st-key-wa_agent_bubble_"] [data-testid="stCaptionContainer"] p { color: var(--wa-text); font-weight: 600; }
:is(.st-key-wa_composer_preview, .st-key-wa_composer_entry) [data-testid="stHorizontalBlock"] {
    flex-wrap: nowrap;
    gap: 4px;
}
.st-key-wa_composer_preview [data-testid="stHorizontalBlock"] { align-items: center; }
.st-key-wa_composer_entry [data-testid="stHorizontalBlock"] { align-items: flex-end; }
:is(.st-key-wa_composer_preview, .st-key-wa_composer_entry) [data-testid="stColumn"] {
    flex: 1 1 0;
    width: auto;
    min-width: 0;
}
.st-key-wa_composer_preview [data-testid="stColumn"]:last-child,
.st-key-wa_composer_entry [data-testid="stColumn"]:first-child {
    flex: 0 0 44px;
    width: 44px;
}
.st-key-wa_composer :is(.st-key-chat_attachment_menu, .st-key-chat_remove_attachment) button {
    justify-content: center;
    box-sizing: border-box;
    width: 44px;
    max-width: 44px;
    flex-wrap: nowrap;
    overflow: hidden;
    white-space: nowrap;
    min-height: 44px;
    padding: 0;
    border: 1px solid transparent;
    border-radius: 7px;
    background: transparent;
    color: var(--wa-text);
}
.st-key-wa_composer :is(.st-key-chat_attachment_menu, .st-key-chat_remove_attachment) button:not(:disabled):hover {
    background: var(--wa-panel);
    border-color: var(--wa-border);
    color: var(--wa-accent);
}
/* Keep accessible names in the DOM while rendering just the control icons. */
.st-key-wa_composer :is(.st-key-chat_attachment_menu, .st-key-chat_remove_attachment) button :is([data-testid="stMarkdownContainer"], p) {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip-path: inset(50%);
    white-space: nowrap;
}
.st-key-chat_attachment_menu [data-testid="stPopoverButton"] > div > div[aria-hidden="true"] { display: none; }
.st-key-wa_composer [data-testid="stMarkdownContainer"]:has(.wa-preview-list),
.st-key-wa_composer .wa-preview-list { margin-bottom: 0; }
.st-key-wa_composer .wa-preview-row {
    background: var(--wa-panel);
    border-color: transparent;
    padding-block: 5px;
}
.st-key-wa_composer [data-testid="stChatInput"] textarea:focus-visible {
    outline: 2px solid var(--wa-accent);
    outline-offset: 1px;
    border-radius: 6px;
}
.st-key-wa_composer [data-testid="stCaptionContainer"] { opacity: 1; }
.st-key-wa_composer [data-testid="stCaptionContainer"] p { color: var(--wa-muted); }

.wa-overview-date {
    margin: 3px 0 9px;
    color: var(--wa-muted);
    font-size: .84rem;
}
.st-key-wa_overview_panel .wa-overview-counts {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 7px;
    margin: 0;
    padding: 0;
}
.wa-overview-counts > div {
    display: flex;
    flex-direction: column;
    gap: 2px;
    padding: 6px 9px;
    border: 1px solid var(--wa-border);
    border-radius: 8px;
    background: var(--wa-subtle);
}
.wa-overview-counts dt { color: var(--wa-muted); font-size: .8rem; }
.wa-overview-counts dd {
    margin: 0;
    color: var(--wa-text);
    font-size: 1.42rem;
    font-weight: 650;
    font-variant-numeric: tabular-nums;
    line-height: 1.1;
}
:is(.st-key-wa_events_panel, .st-key-wa_notes_panel, .st-key-wa_files_panel)
    [data-testid="stMarkdownContainer"]:has(.wa-preview-list) { margin-bottom: 0; }
:is(.st-key-wa_events_panel, .st-key-wa_notes_panel, .st-key-wa_files_panel) .wa-preview-list {
    gap: 4px;
    margin-bottom: 0;
}
:is(.st-key-wa_events_panel, .st-key-wa_notes_panel, .st-key-wa_files_panel) .wa-preview-row {
    grid-template-columns: 27px minmax(0, 1fr);
    gap: 7px;
    padding: 5px 7px;
}
:is(.st-key-wa_events_panel, .st-key-wa_notes_panel, .st-key-wa_files_panel) .wa-preview-icon {
    height: 27px;
}
.st-key-wa_notes_panel .wa-preview-detail { line-height: 1.45; }

[class*="st-key-wa_records_header_"] [data-testid="stHorizontalBlock"],
[class*="st-key-wa_record_card_"] [data-testid="stHorizontalBlock"] {
    flex-wrap: nowrap;
    align-items: flex-start;
    gap: 8px;
}
:is([class*="st-key-wa_records_header_"], [class*="st-key-wa_record_card_"]) [data-testid="stColumn"]:first-child {
    flex: 1 1 0;
    width: auto;
    min-width: 0;
}
[class*="st-key-wa_records_header_"] [data-testid="stColumn"]:last-child {
    flex: 0 0 auto;
    width: auto;
    min-width: 0;
}
.wa-record-subtitle {
    margin: 3px 0 0;
    color: var(--wa-muted);
    font-size: .86rem;
    line-height: 1.4;
}
:is([class*="st-key-wa_records_header_"], .st-key-wa_record_dialog) [data-testid="stBaseButton-primary"],
.st-key-wa_record_dialog [data-testid="stBaseButton-primaryFormSubmit"] {
    min-height: 40px;
    background: var(--wa-accent-bg);
    border-color: var(--wa-accent-border);
    color: var(--wa-accent);
}
[class*="st-key-wa_record_card_"] {
    min-width: 0;
    padding: 9px 10px;
    border: 1px solid var(--wa-border);
    border-radius: 10px;
    background: var(--wa-subtle);
}
[class*="st-key-wa_record_card_"] [data-testid="stColumn"]:last-child {
    flex: 0 0 38px;
    width: 38px;
    min-width: 0;
}
[class*="st-key-wa_record_menu_"] button[data-testid="stPopoverButton"] {
    width: 38px;
    min-height: 40px;
    justify-content: center;
    padding: 0;
    border-color: transparent;
    background: transparent;
    color: var(--wa-muted);
}
[class*="st-key-wa_record_menu_"] button[data-testid="stPopoverButton"] :is([data-testid="stMarkdownContainer"], p) {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip-path: inset(50%);
    white-space: nowrap;
}
[class*="st-key-wa_record_menu_"] [data-testid="stPopoverButton"] > div > div[aria-hidden="true"] {
    display: none;
}
:is(.st-key-wa_manager_notes, .st-key-wa_manager_events, .st-key-wa_record_dialog)
    :is(button, input, textarea, [role="combobox"], summary):focus-visible {
    outline: 2px solid var(--wa-accent);
    outline-offset: 1px;
}
.wa-note-content, .wa-agenda-event {
    display: grid;
    grid-template-columns: 30px minmax(0, 1fr);
    align-items: start;
    gap: 8px;
}
.wa-record-icon {
    display: grid;
    place-items: center;
    width: 30px;
    height: 30px;
    border-radius: 7px;
    background: var(--wa-accent-bg);
    color: var(--wa-accent);
}
.wa-record-meta {
    margin: 0 0 1px;
    color: var(--wa-muted);
    font-size: .77rem;
    font-weight: 600;
}
.wa-record-text {
    margin: 0;
    color: var(--wa-text);
    white-space: pre-wrap;
    overflow-wrap: anywhere;
    text-align: start;
}
[class*="st-key-wa_record_card_"] .wa-record-text {
    font-size: .9rem;
    line-height: 1.42;
}
[class*="st-key-wa_record_card_note_"] [data-testid="stMarkdownContainer"]:has(.wa-note-content) {
    margin-bottom: 0;
}
[class*="st-key-wa_record_tools_"] [data-testid="stTextInputRootElement"],
.st-key-wa_record_dialog :is(input, textarea, [data-baseweb="base-input"],
    [data-testid="stDateInputField"], [data-testid="stTimeInputTimeDisplay"]) {
    background: var(--wa-subtle);
    color: var(--wa-text);
}
[class*="st-key-wa_record_tools_"] [data-testid="stTextInputIcon"] { color: var(--wa-muted); }
.st-key-wa_record_dialog :is([data-testid="stDateInputField"], [data-testid="stTimeInputTimeDisplay"]) span {
    color: var(--wa-muted);
}
.st-key-wa_record_dialog :is([data-testid="stDateInputField"], [data-testid="stTimeInputTimeDisplay"])
    [role="spinbutton"] {
    color: var(--wa-text);
}
.st-key-wa_manager_events [data-variant="segmented_control"] {
    background: var(--wa-panel);
    border-color: var(--wa-border);
    color: var(--wa-text);
}
.st-key-wa_manager_events [data-variant="segmented_control"][data-selected] {
    background: var(--wa-accent-bg);
    border-color: var(--wa-accent-border);
    color: var(--wa-accent);
}
[class*="st-key-wa_record_card_"] [data-testid="stExpander"] details {
    border-color: var(--wa-border);
}
[class*="st-key-wa_record_card_"] [data-testid="stExpander"] summary {
    min-height: 40px;
    background: var(--wa-panel);
    color: var(--wa-text);
}
.wa-overview-counts.wa-agenda-counts {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 6px;
    margin: 0;
    padding: 0;
}
.wa-agenda-counts dt { overflow-wrap: anywhere; }
.wa-agenda-section {
    margin: 5px 0 0;
    color: var(--wa-text);
    font-size: .97rem;
}
.wa-agenda-date {
    margin: 0;
    color: var(--wa-muted);
    font-size: .8rem;
    font-weight: 600;
}
.wa-agenda-event { grid-template-columns: minmax(47px, max-content) minmax(0, 1fr); }
.wa-event-time {
    padding-top: 2px;
    color: var(--wa-muted);
    font-size: .78rem;
    font-variant-numeric: tabular-nums;
}
.wa-event-content {
    min-width: 0;
    border-left: 2px solid var(--wa-accent-border);
    padding-left: 9px;
}
.wa-event-content h5 {
    margin: 0 0 2px;
    color: var(--wa-text);
    overflow-wrap: anywhere;
    font-size: .94rem;
    line-height: 1.35;
    text-align: start;
}

.wa-schedule-label {
    margin: 0;
    padding: 0;
    color: var(--wa-muted);
    font-size: .76rem;
    font-weight: 650;
    letter-spacing: .065em;
    line-height: 1.35;
}
.st-key-wa_schedule_upcoming {
    border-top: 1px solid var(--wa-border);
    padding-top: .5rem;
}

[data-testid="stSidebar"] {
    width: 216px;
    min-width: 216px;
    max-width: 216px;
    color: var(--wa-text);
    background: var(--wa-sidebar);
    border-right: 1px solid var(--wa-border);
}
[data-testid="stSidebar"][aria-expanded="false"] {
    min-width: 0;
    max-width: 0;
    border: 0;
    overflow: hidden;
    visibility: hidden;
}
[data-testid="stSidebar"] [data-testid="stSidebarContent"] > [data-testid="stVerticalBlock"] {
    gap: .38rem;
}
.wa-sidebar-brand {
    display: flex;
    align-items: center;
    gap: 9px;
    color: var(--wa-text);
    font-size: .99rem;
    font-weight: 700;
    padding-bottom: 10px;
}
.wa-sidebar-section-title {
    margin: 9px 0 1px;
    color: var(--wa-muted);
    font-size: .7rem;
    font-weight: 650;
    text-transform: uppercase;
    letter-spacing: .075em;
}
.st-key-wa_sidebar_nav :is([data-testid="stBaseButton-primary"], [data-testid="stBaseButton-secondary"]) {
    justify-content: flex-start;
    gap: 9px;
    min-height: 38px;
    padding: 0 10px;
    color: var(--wa-text);
    background: transparent;
    border: 1px solid transparent;
    border-radius: 8px;
    box-shadow: none;
}
.st-key-wa_sidebar_nav :is([data-testid="stBaseButton-primary"], [data-testid="stBaseButton-secondary"]) > div {
    justify-content: flex-start;
    text-align: left;
    width: 100%;
}
.st-key-wa_sidebar_nav [data-testid="stBaseButton-secondary"]:not(:disabled):hover {
    background: var(--wa-subtle);
}
.st-key-wa_sidebar_nav [data-testid="stBaseButton-primary"] {
    color: var(--wa-accent);
    background: var(--wa-accent-bg);
    border-color: var(--wa-accent-border);
}
.st-key-wa_sidebar_nav [data-testid="stBaseButton-secondary"]:disabled {
    color: var(--wa-muted);
    opacity: .75;
}
.st-key-wa_sidebar_nav button:focus:not(:focus-visible) { outline: none; box-shadow: none; }
.st-key-wa_sidebar_nav button:focus-visible { outline-offset: -3px; }
[data-testid="stSidebar"] hr { margin: .4rem 0; border-color: var(--wa-border); }

/* Anchor workspace hints to their controls instead of the shared tooltip portal. */
.st-key-hdr_theme_toggle_btn button { --wa-tooltip: "Toggle theme"; }
[class*="st-key-wa_menu_chat_"] [data-testid="stPopoverButton"] { --wa-tooltip: "Chat options"; }
[class*="st-key-wa_menu_activity_"] [data-testid="stPopoverButton"] { --wa-tooltip: "Activity options"; }
[class*="st-key-wa_menu_notes_"] [data-testid="stPopoverButton"] { --wa-tooltip: "Notes options"; }
[class*="st-key-wa_menu_events_"] [data-testid="stPopoverButton"] { --wa-tooltip: "Events options"; }
[class*="st-key-wa_menu_upcoming_"] [data-testid="stPopoverButton"] { --wa-tooltip: "Upcoming options"; }
[class*="st-key-wa_menu_files_"] [data-testid="stPopoverButton"] { --wa-tooltip: "Files options"; }
[class*="st-key-wa_menu_"] [data-testid="stPopoverButton"] [data-testid="stMarkdownContainer"] {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip-path: inset(50%);
    white-space: nowrap;
}
:is(.st-key-hdr_theme_toggle_btn button, [class*="st-key-wa_menu_"] [data-testid="stPopoverButton"]) {
    position: relative;
}
body:not(:has([data-testid="stDialog"] [role="dialog"], [data-testid="stPopoverBody"]))
    :is(.st-key-hdr_theme_toggle_btn button, [class*="st-key-wa_menu_"] [data-testid="stPopoverButton"]):not([aria-expanded="true"]):is(:hover, :focus-visible)::after {
    content: var(--wa-tooltip);
    position: absolute;
    z-index: 10;
    top: calc(100% + 5px);
    right: 0;
    padding: .3rem .5rem;
    border: 1px solid var(--wa-border);
    border-radius: 6px;
    color: var(--wa-text);
    background: var(--wa-panel);
    font-size: .75rem;
    font-weight: 500;
    white-space: nowrap;
    pointer-events: none;
}

.st-key-wa_manager_files:not(:has(.wa-files-current)),
[data-testid="stLayoutWrapper"]:has(> .st-key-wa_manager_files):not(:has(.wa-files-current)) {
    display: none !important;
}
[class*="st-key-wa_manager_"] :is([data-testid="stText"], [data-testid="stText"] pre) {
    white-space: pre-wrap;
    overflow-wrap: anywhere;
    unicode-bidi: plaintext;
    text-align: start;
}
[class*="st-key-wa_manager_"] :is(input, textarea) {
    unicode-bidi: plaintext;
    text-align: start;
}
[class*="st-key-wa_manager_"] :is(input, textarea)::placeholder {
    color: var(--wa-muted);
    opacity: 1;
}
[class*="st-key-wa_manager_"] [role="tablist"] {
    max-width: 100%;
    overflow-x: auto;
}

:is([data-testid="stModal"], [data-testid="stPopoverBody"], [data-testid="stDialog"] [role="dialog"]) {
    color: var(--wa-text);
    background: var(--wa-panel);
}
:is([data-testid="stDialog"], [data-testid="stModal"], [data-testid="stPopoverBody"],
    .st-key-wa_header_actions, .st-key-wa_workspace)
    :is([data-testid="stBaseButton-secondary"], [data-testid="stPopoverButton"], [data-testid="stBaseButton-secondaryFormSubmit"]) {
    color: var(--wa-text);
    background: var(--wa-subtle);
    border: 1px solid var(--wa-border);
    border-radius: 8px;
}
:is([data-testid="stDialog"], [data-testid="stModal"], [data-testid="stPopoverBody"],
    .st-key-wa_header_actions, .st-key-wa_workspace)
    :is([data-testid="stBaseButton-secondary"], [data-testid="stPopoverButton"], [data-testid="stBaseButton-secondaryFormSubmit"]):not(:disabled):is(:hover,:focus-visible) {
    color: var(--wa-accent);
    border-color: var(--wa-accent-border);
}
:is([data-testid="stDialog"], [data-testid="stModal"], [data-testid="stPopoverBody"], [class*="st-key-wa_manager_"]) :is(
    [data-testid="stMarkdownContainer"], [data-testid="stWidgetLabel"], [data-testid="stText"]
) { color: var(--wa-text); }
:is([data-testid="stDialog"], [data-testid="stModal"], [data-testid="stPopoverBody"], [class*="st-key-wa_manager_"]) [data-testid="stCaptionContainer"] {
    color: var(--wa-muted);
}
:is([data-testid="stDialog"], [data-testid="stModal"], [data-testid="stPopoverBody"], [class*="st-key-wa_manager_"]) :is(
    [role="combobox"], [data-testid="stTextInput"] input, [data-testid="stTextArea"] textarea,
    [data-testid="stFileUploaderDropzone"]
) {
    color: var(--wa-text);
    background: var(--wa-subtle);
}
:is([data-testid="stDialog"], [data-testid="stModal"], [data-testid="stPopoverBody"], [class*="st-key-wa_manager_"])
    :is([role="group"]:has(> [role="combobox"]), [data-baseweb="input"], [data-baseweb="textarea"],
    [data-testid="stFileUploaderDropzone"]) {
    border-color: var(--wa-strong-border);
    background: var(--wa-subtle);
}
[role="listbox"]:has([role="option"]) {
    background: var(--wa-panel);
    color: var(--wa-text);
}

.st-key-wa_composer [data-testid="stChatInput"],
.st-key-wa_composer [data-testid="stChatInput"] > div {
    background: transparent;
    border: 0;
    box-shadow: none;
}
.st-key-wa_composer [data-testid="stChatInput"] { padding: 0; }
.st-key-wa_composer [data-testid="stChatInput"] > div { padding: 2px 0; }
.st-key-wa_chat_panel [data-testid="stChatInput"] :is([data-testid="stChatInputTextArea"], [data-baseweb="textarea"], [data-baseweb="base-input"], textarea) {
    background: var(--wa-subtle) !important;
}
.st-key-wa_chat_panel [data-testid="stChatInput"] textarea {
    color: var(--wa-text);
    font-size: .94rem;
    unicode-bidi: plaintext;
    text-align: start;
}
.st-key-wa_chat_panel [data-testid="stChatInput"] textarea::placeholder {
    color: var(--wa-placeholder);
    opacity: 1;
}
.st-key-wa_chat_panel [data-testid="stChatInput"] button:not(:disabled) {
    background: var(--wa-send);
    color: var(--wa-send-text);
    border-radius: 7px;
}
.st-key-wa_chat_panel [data-testid="stChatInput"] [data-testid="stChatInputSubmitButton"]:disabled {
    color: var(--wa-muted);
    background: var(--wa-bg);
    border: 1px solid var(--wa-strong-border);
    border-radius: 7px;
    opacity: 1;
}
.st-key-wa_chat_panel [data-testid="stChatInput"] [data-testid="stChatInputSubmitButton"]:disabled svg {
    color: inherit;
}
:is(
    [data-testid="stSidebar"], [data-testid="stHeader"], .st-key-wa_header_actions,
    .st-key-wa_workspace, [data-testid="stDialog"], [data-testid="stPopoverBody"]
) :is(button, a, [role="tab"]):focus-visible {
    outline: 2px solid var(--wa-accent);
    outline-offset: 2px;
}

/* Compact desktop and tablet retain the two panels until the workspace gets narrow. */
@media (max-width: 1100px) {
    [data-testid="stSidebar"][aria-expanded="true"] {
        min-width: 184px;
        max-width: 184px;
    }
    [data-testid="stMainBlockContainer"] {
        padding-inline: 16px;
    }
    .st-key-wa_workspace > [data-testid="stLayoutWrapper"] > [data-testid="stHorizontalBlock"] {
        gap: 1rem;
    }
    .st-key-wa_header_actions { gap: .45rem; }
}

@media (max-width: 820px) {
    :is(.st-key-wa_header_frame, .st-key-wa_workspace) > [data-testid="stLayoutWrapper"] > [data-testid="stHorizontalBlock"] {
        flex-direction: column;
        align-items: stretch;
        gap: .65rem;
    }
    :is(.st-key-wa_header_frame, .st-key-wa_workspace) > [data-testid="stLayoutWrapper"]
        > [data-testid="stHorizontalBlock"] > [data-testid="stColumn"] {
        width: 100%;
        max-width: 100%;
        flex: 0 0 auto;
    }
    .st-key-wa_header_actions {
        justify-content: flex-start;
        flex-wrap: wrap;
        gap: .35rem;
    }
    .st-key-wa_header_actions :is([data-testid="stPopoverButton"], button) {
        min-height: 44px;
        padding-inline: 7px;
        font-size: .83rem;
    }
    .wa-user-bubble { max-width: 94%; }
    .wa-user-bubble small {
        max-width: 100%;
        overflow-wrap: anywhere;
    }
    [class*="st-key-wa_agent_bubble_"] {
        max-width: 100%;
    }
    [class*="st-key-wa_agent_bubble_"] :is([data-testid="stElementContainer"], [data-testid="stMarkdownContainer"]) {
        min-width: 0;
        max-width: 100%;
    }
    [class*="st-key-wa_agent_bubble_"] [data-testid="stMarkdownContainer"] :is(table, pre, [data-testid="stCode"]) {
        max-width: 100%;
        overflow-x: auto;
        overscroll-behavior-x: contain;
    }
    [class*="st-key-wa_agent_bubble_"] [data-testid="stMarkdownContainer"] table {
        display: block;
    }
    .st-key-wa_workspace [data-testid="stPopoverButton"] { min-width: 44px; min-height: 44px; }
    .st-key-wa_chat_panel [data-testid="stChatInputSubmitButton"] {
        min-width: 44px;
        min-height: 44px;
    }
    .wa-preview-detail { font-size: .85rem; }
    .wa-file-status { font-size: .78rem; }
}

@media (max-width: 700px) {
    [data-testid="stMainBlockContainer"] { padding: 3.15rem 12px 1.4rem; }
    [data-testid="stSidebar"][aria-expanded="true"] {
        position: fixed;
        inset: 0 auto 0 0;
        min-width: 0;
        max-width: min(280px, 86vw);
        width: min(280px, 86vw) !important;
        height: 100dvh !important;
    }
    [data-testid="stSidebarCollapseButton"] {
        visibility: visible;
        opacity: 1;
    }
    :is([data-testid="stExpandSidebarButton"], [data-testid="stSidebarCollapseButton"] button) {
        min-width: 44px;
        min-height: 44px;
    }
    .st-key-wa_sidebar_nav :is([data-testid="stBaseButton-primary"], [data-testid="stBaseButton-secondary"]),
    [class*="st-key-wa_manager_"] :is([role="tab"], button, [role="combobox"]) { min-height: 44px; }
    :is(.st-key-wa_chat_panel, .st-key-wa_activity_panel, .st-key-wa_notes_panel,
        .st-key-wa_events_panel, .st-key-wa_overview_panel, .st-key-wa_files_panel, [class*="st-key-wa_manager_"]) {
        padding: 9px 10px;
        gap: .4rem;
    }
    .st-key-wa_workspace [data-testid="stColumn"] > [data-testid="stVerticalBlock"] {
        gap: .55rem;
    }
    :is(.st-key-wa_chat_panel, .st-key-wa_activity_panel, .st-key-wa_notes_panel,
        .st-key-wa_events_panel, .st-key-wa_overview_panel, .st-key-wa_files_panel) > [data-testid="stLayoutWrapper"]:first-child
        > [data-testid="stHorizontalBlock"] {
        flex-wrap: nowrap;
        align-items: center;
    }
    :is(.st-key-wa_chat_panel, .st-key-wa_activity_panel, .st-key-wa_notes_panel,
        .st-key-wa_events_panel, .st-key-wa_overview_panel, .st-key-wa_files_panel) > [data-testid="stLayoutWrapper"]:first-child
        > [data-testid="stHorizontalBlock"] > [data-testid="stColumn"]:first-child {
        flex: 1 1 0;
        width: auto;
    }
    :is(.st-key-wa_chat_panel, .st-key-wa_activity_panel, .st-key-wa_notes_panel,
        .st-key-wa_events_panel, .st-key-wa_overview_panel, .st-key-wa_files_panel) > [data-testid="stLayoutWrapper"]:first-child
        > [data-testid="stHorizontalBlock"] > [data-testid="stColumn"]:last-child {
        flex: 0 0 44px;
        width: 44px;
    }
    [class*="st-key-wa_agent_message_"] { padding-left: 32px; }
    .wa-user-bubble,
    [class*="st-key-wa_agent_bubble_"] { padding: 8px 9px; }
    .st-key-wa_chat_panel [data-testid="stChatInput"] textarea { font-size: 1rem; }
    [data-testid="stPopoverBody"] { max-width: calc(100dvw - 16px); }
    [data-testid="stDialog"] {
        padding: 8px 0;
    }
    [data-testid="stDialog"] > div:has([role="dialog"]) {
        width: calc(100dvw - 16px);
        max-width: calc(100dvw - 16px);
        min-width: 0;
        margin: 8px;
    }
    [data-testid="stDialog"] [role="dialog"] > h2 {
        padding: 14px 54px 8px 14px;
    }
    [data-testid="stDialog"] [role="dialog"] > div {
        padding: 8px 14px 14px;
        min-width: 0;
    }
    [data-testid="stDialog"] button[aria-label="Close"] {
        top: 5px;
        right: 5px;
        width: 44px;
        height: 44px;
        color: var(--wa-text);
    }
    [data-testid="stDialog"] [data-testid="stHorizontalBlock"] {
        flex-wrap: wrap;
        gap: .5rem;
    }
    [data-testid="stDialog"] [data-testid="stHorizontalBlock"] > [data-testid="stColumn"] {
        min-width: 0;
        flex: 1 1 125px;
    }
    [data-testid="stDialog"] :is([role="tab"], button:not([aria-label="Close"]), [role="combobox"]) {
        min-height: 44px;
    }
    [data-testid="stDialog"] [role="tablist"] {
        max-width: 100%;
        overflow-x: auto;
    }
    [data-testid="stDialog"] :is([data-testid="stText"], [data-testid="stText"] pre) {
        white-space: pre-wrap;
        overflow-wrap: anywhere;
    }
}
"""

DARK_CSS = """
:root {
    --wa-bg: #0e1420;
    --wa-sidebar: #101927;
    --wa-panel: #151f30;
    --wa-subtle: #111a29;
    --wa-border: #2a3950;
    --wa-strong-border: #455770;
    --wa-text: #edf2f9;
    --wa-muted: #a9bad0;
    --wa-accent: #81caff;
    --wa-accent-bg: #1b334c;
    --wa-accent-border: #3a6384;
    --wa-user-bg: #164563;
    --wa-user-text: #e2e8f0;
    --wa-user-border: #225775;
    --wa-assistant-bg: #171e2c;
    --wa-assistant-text: #e2e8f0;
    --wa-assistant-border: #354258;
    --wa-placeholder: #a9bad0;
    --wa-ok: #72d4a9;
    --wa-warning: #fbbf24;
    --wa-danger: #fca5a5;
    --wa-send: #81caff;
    --wa-send-text: #102638;
}
"""

LIGHT_CSS = """
:root {
    --wa-bg: #edf2f7;
    --wa-sidebar: #f8fafc;
    --wa-panel: #ffffff;
    --wa-subtle: #f5f8fc;
    --wa-border: #d3deea;
    --wa-strong-border: #9cacc0;
    --wa-text: #172438;
    --wa-muted: #475569;
    --wa-accent: #075a9c;
    --wa-accent-bg: #e6f1fc;
    --wa-accent-border: #a9c8e5;
    --wa-user-bg: #dbeafe;
    --wa-user-text: #1e3a5f;
    --wa-user-border: #bfdbfe;
    --wa-assistant-bg: #f1f5f9;
    --wa-assistant-text: #1e293b;
    --wa-assistant-border: #d3deea;
    --wa-placeholder: #475569;
    --wa-ok: #166646;
    --wa-warning: #854d0e;
    --wa-danger: #991b1b;
    --wa-send: #075a9c;
    --wa-send-text: #ffffff;
}
"""

if st.session_state.dark_mode:
    st.markdown(f"<style>{BASE_CSS}{DARK_CSS}</style>", unsafe_allow_html=True)
else:
    st.markdown(f"<style>{BASE_CSS}{LIGHT_CSS}</style>", unsafe_allow_html=True)

# ==========================================
# SVG Icons Helpers
# ==========================================
def svg_icon(name, size=16, color="currentColor"):
    icons = {
        "events": f'<svg width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" stroke="{color}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect width="18" height="18" x="3" y="4" rx="2" ry="2"/><line x1="16" x2="16" y1="2" y2="6"/><line x1="8" x2="8" y1="2" y2="6"/><line x1="3" x2="21" y1="10" y2="10"/></svg>',
        "notes": f'<svg width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" stroke="{color}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M16 3H5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V8Z"/><path d="M15 3v5h5"/><path d="M9 13h6"/><path d="M9 17h4"/></svg>',
        "pdf": f'<svg width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" stroke="{color}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M14.5 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7.5L14.5 2z"/><polyline points="14 2 14 8 20 8"/><path d="M9 15v-4h2a1.5 1.5 0 0 1 0 3H9"/></svg>',
        "doc": f'<svg width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" stroke="{color}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M14.5 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7.5L14.5 2z"/><polyline points="14 2 14 8 20 8"/><line x1="8" y1="13" x2="16" y2="13"/><line x1="8" y1="17" x2="12" y2="17"/></svg>',
        "text": f'<svg width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" stroke="{color}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M6 3h8l4 4v14H6zM14 3v5h4M9 12h6m-6 4h6"/></svg>',
        "markdown": f'<svg width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" stroke="{color}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="6" width="18" height="12" rx="2"/><path d="M6 14v-4l2 2 2-2v4m6-4v4m-2-2 2 2 2-2"/></svg>',
    }
    return icons.get(name, "")


def render_dashboard_rows(rows):
    markup = ['<div class="wa-preview-list">']
    for icon, title, detail, status in rows:
        badge = ""
        if status:
            badge_class = {"ready": "wa-file-ready", "failed": "wa-file-failed"}.get(status, "")
            badge = f'<span class="wa-file-status {badge_class}">{html.escape(status.title())}</span>'
        markup.append(
            '<div class="wa-preview-row">'
            f'<div class="wa-preview-icon" aria-hidden="true">{svg_icon(icon, 17)}</div>'
            f'<div><div class="wa-preview-title" dir="auto">{html.escape(title)}</div>'
            f'<div class="wa-preview-detail" dir="auto">{html.escape(detail)}</div>{badge}</div></div>'
        )
    markup.append("</div>")
    st.markdown("".join(markup), unsafe_allow_html=True)


def render_attachment_preview(attachment, *, compact=False, processing=False):
    extension = os.path.splitext(attachment.name)[1].lower()
    icon = {".pdf": "pdf", ".docx": "doc", ".txt": "text", ".md": "markdown"}.get(extension, "doc")
    size = _format_file_size(attachment.size) if attachment.size is not None else "Size unavailable"
    count = getattr(attachment, "extracted_chars", None)
    extracted = f"{count:,} extracted characters" if count is not None and not compact else ""
    detail = " · ".join(filter(None, (extension.lstrip(".").upper(), size, extracted)))
    if compact:
        arabic = prefers_arabic(attachment.text or attachment.name)
        status = ""
        if processing:
            status = ("Processing…", "جارٍ المعالجة…")[arabic]
        elif attachment.status == "failed":
            status = ("Couldn’t read file", "تعذّرت قراءة الملف")[arabic]
        badge = f'<span role="status" dir="auto">{html.escape(status)}</span>' if status else ""
        st.markdown(
            '<div class="wa-composer-file">'
            f'<div class="wa-preview-icon" aria-hidden="true">{svg_icon(icon, 17)}</div>'
            f'<div><div class="wa-preview-title" dir="auto">{html.escape(attachment.name)}</div>'
            f'<div class="wa-composer-file-meta"><span dir="ltr">{html.escape(detail)}</span>'
            f'{badge}</div></div></div>',
            unsafe_allow_html=True,
        )
    else:
        render_dashboard_rows([(icon, attachment.name, detail, attachment.status)])


def _open_advanced_settings():
    st.session_state["wa_advanced_settings"] = True
    _select_workspace("Settings")


def _set_document_excerpt(attachment, excerpt):
    if st.session_state.get("chat_request") or _ready_attachment() is not attachment:
        return
    st.session_state.document_excerpt = excerpt
    st.session_state.pop("document_excerpt_offer", None)
    revision = st.session_state.get("document_attachment_revision", 0)
    st.session_state[f"document_picker_{revision}"] = False


def _queue_document_summary(prompt, attachment, intent):
    state = st.session_state
    arabic = prefers_arabic(prompt)
    excerpt = state.get("document_excerpt")
    message = {"role": "user", "content": prompt, "status": "queued", "arabic": arabic, "document_summary": True}
    state.messages.append(message)
    for key in ("context_notice", "agent_feedback", "agent_feedback_status"):
        state.pop(key, None)
    if intent == "excerpt" and excerpt is None:
        notice = ("Select an excerpt, then send your request again.",
                  "اختر مقتطفًا، ثم أرسل طلبك مرة أخرى.")[arabic]
        message.update(status="rejected", action_view=ChatActionView(notices=(notice,)))
        state.document_excerpt_offer = True
        state.last_tool_activity = [("Request", "rejected")]
        _session_usage().record(RequestUsage(state.selected_model_id, "rejected", metadata="not applicable",
                                              provider=state.selected_provider))
        return
    start, end = excerpt if excerpt and intent != "full" else (1, len(attachment.text))
    document = prepare_document_summary(attachment.text, start, end, prompt.strip(),
                                        extraction_limited=bool(attachment.limits))
    state.chat_request = ChatRequest(message, state.selected_model_id, attachment, Lock(), OperationJournal(),
                                    provider=state.selected_provider, document_summary=document)
    state.last_tool_activity = [("Request", "running")]


def _document_excerpt_picker(attachment, arabic, key):
    source = attachment.text
    total = len(source)
    chosen_start, chosen_end = st.session_state.get("document_excerpt", (1, min(total, 1_000)))
    paragraphs = []
    offset = 0
    for line in source.splitlines(keepends=True):
        end = offset + len(line)
        if line.strip():
            paragraphs.append((offset + 1, end))
        offset = end

    paragraph_mode = False
    if 1 < len(paragraphs) <= 200:
        options = ("Paragraphs", "Characters") if not arabic else ("الفقرات", "الأحرف")
        paragraph_mode = st.radio(("Select by", "طريقة الاختيار")[arabic], options, horizontal=True,
                                  key=f"{key}_type") == options[0]
    start_col, end_col = st.columns(2, gap="small")
    if paragraph_mode:
        selections = range(1, len(paragraphs) + 1)
        first = next((index for index, bounds in enumerate(paragraphs, 1) if bounds[1] >= chosen_start), 1)
        last = next((index for index, bounds in enumerate(paragraphs, 1) if bounds[1] >= chosen_end), len(paragraphs))
        first = start_col.selectbox(("First paragraph", "الفقرة الأولى")[arabic], selections,
                                    index=first - 1, key=f"{key}_first_paragraph")
        last = end_col.selectbox(("Last paragraph", "الفقرة الأخيرة")[arabic], selections,
                                 index=last - 1, key=f"{key}_last_paragraph")
        start, end = paragraphs[first - 1][0], paragraphs[last - 1][1]
    else:
        start = start_col.number_input(("First character", "الحرف الأول")[arabic], 1, total, chosen_start,
                                       key=f"{key}_first_character")
        end = end_col.number_input(("Last character", "الحرف الأخير")[arabic], 1, total, chosen_end,
                                   key=f"{key}_last_character")
    try:
        plan = prepare_document_summary(source, start, end, extraction_limited=bool(attachment.limits))
    except ValueError:
        st.error(("Choose an ordered range containing text.", "اختر نطاقًا مرتبًا يحتوي على نص.")[arabic])
        return
    preview_length = 240
    snippet = source[start - 1:min(end, start - 1 + preview_length)].strip()
    if plan.scope.count > preview_length:
        snippet += "…"
    st.html(f'<div class="wa-source-preview" dir="auto">{html.escape(snippet)}</div>')
    st.caption(plan.scope.coverage(arabic, preview=True))
    required, budget, _ = plan.budget(st.session_state.selected_provider)
    if required > budget:
        st.warning(("Choose a shorter excerpt.", "اختر مقتطفًا أقصر.")[arabic])
    st.button(("Use excerpt", "استخدم المقتطف")[arabic], key=f"{key}_apply", disabled=required > budget,
              on_click=_set_document_excerpt, args=(attachment, (start, end)))


def render_document_actions(attachment, disabled):
    state = st.session_state
    arabic = prefers_arabic(attachment.text)
    excerpt = state.get("document_excerpt")
    start, end = excerpt or (1, len(attachment.text))
    document = prepare_document_summary(attachment.text, start, end, extraction_limited=bool(attachment.limits))
    required, budget, _ = document.budget(state.selected_provider)
    oversized = required > budget

    if attachment.limits:
        st.caption(("Only part of this document could be read.",
                    "أمكن قراءة جزء من هذا المستند فقط.")[arabic])
    if excerpt:
        st.caption(("Excerpt selected for summaries.", "مقتطف محدد لطلبات التلخيص.")[arabic])
    if oversized:
        st.caption(("Too long to summarize at once. Choose an excerpt or review your settings.",
                    "النص أطول من أن يُلخّص دفعة واحدة. اختر مقتطفًا أو راجع الإعدادات.")[arabic])
    offer_excerpt = state.get("document_excerpt_offer", False)
    if not (oversized or excerpt or offer_excerpt):
        return
    with st.container(key=f"wa_document_actions_{'rtl' if arabic else 'ltr'}", horizontal=True, gap="xxsmall"):
        key = f"document_picker_{state.get('document_attachment_revision', 0)}"
        label = (("Change excerpt", "غيّر المقتطف") if excerpt else ("Select excerpt", "اختر مقتطفًا"))[arabic]
        with st.popover(label, icon=":material/segment:", key=key, on_change="rerun", disabled=disabled) as picker:
            if picker.open:
                _document_excerpt_picker(attachment, arabic, key)
        if excerpt:
            st.button(("Clear excerpt", "أزل تحديد المقتطف")[arabic], key="document_excerpt_clear",
                      icon=":material/close:", on_click=_clear_document_selection, disabled=disabled)
        if oversized or offer_excerpt:
            st.button(("Advanced Settings", "الإعدادات المتقدمة")[arabic], icon=":material/settings:",
                      key="document_advanced_settings", on_click=_open_advanced_settings, disabled=disabled)


# ==========================================
# Workspace managers
# ==========================================
def _select_workspace(page):
    if page == st.session_state.workspace_page:
        return
    st.session_state.workspace_page = page
    st.session_state.workspace_revision += 1
    st.session_state.pop("record_dialog", None)


def _workspace_menu(name):
    revision = st.session_state.workspace_revision
    return st.popover(
        f"{name.title()} options", icon=":material/more_horiz:", key=f"wa_menu_{name}_{revision}",
    )


_RECORDS_PER_PAGE = 8
_EVENT_FILTERS = {"All": None, "Today": "Today", "Upcoming": "Upcoming", "Past": "Past"}


class RecordDialog(NamedTuple):
    kind: Literal["note", "event"]
    action: Literal["add", "edit", "delete"]
    record_id: int | None
    workspace_revision: int
    token: str


def _dashboard_today():
    return date.today()


def _open_record_dialog(kind, action, record_id, revision):
    state = st.session_state
    if state.workspace_revision == revision and state.workspace_page == f"{kind.title()}s":
        state.record_dialog = RecordDialog(kind, action, record_id, revision, uuid4().hex)


def _close_record_dialog():
    st.session_state.pop("record_dialog", None)


def _record_dialog_current(dialog):
    state = st.session_state
    return (
        state.get("record_dialog") == dialog
        and state.workspace_revision == dialog.workspace_revision
        and state.workspace_page == f"{dialog.kind.title()}s"
    )


def _page_number(kind, value):
    st.session_state[f"records_{kind}_page"] = value


def _record_page(kind, records):
    page_key = f"records_{kind}_page"
    last = max(0, (len(records) - 1) // _RECORDS_PER_PAGE)
    page = min(st.session_state.get(page_key, 0), last)
    if page != st.session_state.get(page_key, 0):
        _page_number(kind, page)
    start = _RECORDS_PER_PAGE * page
    return records[start:start + _RECORDS_PER_PAGE], page, last


def _record_pagination(kind, count, page, last):
    if not last:
        return
    start = _RECORDS_PER_PAGE * page
    with st.container(key=f"wa_record_pagination_{kind}", horizontal=True, gap="small",
                      horizontal_alignment="right", vertical_alignment="center"):
        st.caption(f"{start + 1:,}–{min(start + _RECORDS_PER_PAGE, count):,} of {count:,}")
        st.button("Previous", key=f"records_{kind}_previous", icon=":material/chevron_left:",
                  on_click=_page_number, args=(kind, page - 1), disabled=page == 0)
        st.button("Next", key=f"records_{kind}_next", icon=":material/chevron_right:", icon_position="right",
                  on_click=_page_number, args=(kind, page + 1), disabled=page == last)


def _record_heading(kind, subtitle):
    with st.container(key=f"wa_records_header_{kind}", gap="xxsmall"):
        title, action = st.columns([4, 1], gap="small", vertical_alignment="center")
        with title:
            st.html(
                f'<h2 class="wa-card-title">{kind.title()}s</h2>'
                f'<p class="wa-record-subtitle">{html.escape(subtitle)}</p>'
            )
        with action:
            st.button(f"Add {kind}", key=f"records_add_{kind}", type="primary", icon=":material/add:",
                      on_click=_open_record_dialog, args=(kind, "add", None, st.session_state.workspace_revision))


def _record_search(kind):
    return st.text_input(f"Search {kind}s", icon=":material/search:", placeholder=f"Search {kind}s",
                         key=f"records_{kind}_search", label_visibility="collapsed", persist_state="session",
                         on_change=_page_number, args=(kind, 0)).strip().casefold()


def _record_menu(kind, record_id):
    if st.session_state.get("record_dialog"):
        return
    revision = st.session_state.workspace_revision
    with st.popover(f"{kind.title()} #{record_id} actions", icon=":material/more_horiz:", type="tertiary",
                    key=f"wa_record_menu_{kind}_{record_id}", width="content", wrap=False):
        st.button("Edit", icon=":material/edit:", key=f"records_{kind}_edit_{record_id}",
                  on_click=_open_record_dialog, args=(kind, "edit", record_id, revision))
        st.button("Delete", icon=":material/delete:", key=f"records_{kind}_delete_{record_id}",
                  on_click=_open_record_dialog, args=(kind, "delete", record_id, revision))


def _record_excerpt(text):
    preview = "\n".join(text.splitlines()[:4])[:240].rstrip()
    more = len(preview) < len(text.rstrip())
    return preview + ("…" if more else ""), more


def _record_full_text(text, label, key):
    with st.expander(label, key=key, on_change="rerun") as details:
        if details.open:
            st.html(f'<p class="wa-record-text" dir="auto">{html.escape(text)}</p>')


def _note_card(note):
    preview, more = _record_excerpt(note.content)
    safe_preview = html.escape(preview).replace("\n", "&#10;")
    with st.container(key=f"wa_record_card_note_{note.id}", gap="xxsmall"):
        content, menu = st.columns([9, 1], gap="xxsmall", vertical_alignment="top")
        with content:
            st.markdown(
                '<div class="wa-note-content">'
                f'<span class="wa-record-icon" aria-hidden="true">{svg_icon("notes", 17)}</span>'
                f'<div><p class="wa-record-meta">Note #{note.id}</p>'
                f'<p class="wa-record-text" dir="auto">{safe_preview}</p></div></div>',
                unsafe_allow_html=True,
            )
            if more:
                _record_full_text(note.content, "Read full note", f"records_note_read_{note.id}")
        with menu:
            _record_menu("note", note.id)


def _iso_event_date(value):
    try:
        parsed = date.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.isoformat() == value else None


def _iso_event_time(value):
    try:
        parsed = wall_time.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.isoformat(timespec="minutes") == value else None


def _events_agenda(records, today):
    sections = {"Today": [], "Upcoming": [], "Past": [], "Undated": []}
    for event in records:
        day = _iso_event_date(event.date)
        if day is None:
            section = "Undated"
        elif day == today:
            section = "Today"
        else:
            section = "Upcoming" if day > today else "Past"
        sections[section].append((section, day, event))
    ordered = []
    for section, entries in sections.items():
        if section == "Undated":
            entries.sort(key=lambda item: item[2].id, reverse=True)
        else:
            direction = -1 if section == "Past" else 1
            entries.sort(key=lambda item: (
                direction * item[1].toordinal(), _iso_event_time(item[2].time) is None, item[2].time, item[2].id,
            ))
        ordered.extend(entries)
    return ordered


def _event_card(event):
    preview, more = _record_excerpt(event.description)
    time_label = event.time if _iso_event_time(event.time) is not None else "No time"
    description = f'<p class="wa-record-text" dir="auto">{html.escape(preview)}</p>' if preview else ""
    with st.container(key=f"wa_record_card_event_{event.id}", gap="xxsmall"):
        content, menu = st.columns([9, 1], gap="xxsmall", vertical_alignment="top")
        with content:
            st.html(
                '<div class="wa-agenda-event">'
                f'<span class="wa-event-time" dir="ltr">{html.escape(time_label)}</span>'
                f'<div class="wa-event-content"><h5 dir="auto">{html.escape(event.title)}</h5>{description}</div></div>'
            )
            if more:
                _record_full_text(event.description, "Read full description", f"records_event_read_{event.id}")
        with menu:
            _record_menu("event", event.id)


def _save_record_dialog(dialog, operation):
    if not _record_dialog_current(dialog):
        return
    _close_record_dialog()
    result = operation()
    if result.ok:
        _finish_crud(f"{dialog.kind}s_list_cache", result)
    st.session_state.record_dialog = dialog
    st.error(result.message)


def _event_form_fields(record):
    stored_day = _iso_event_date(record.date) if record else _dashboard_today()
    stored_time = _iso_event_time(record.time) if record else None
    title = st.text_input("Title", value=record.title if record else "")
    left, right = st.columns(2, gap="small")
    with left:
        day = st.date_input("Date (optional)", value=stored_day, format="YYYY-MM-DD",
                            min_value=date.min, max_value=date.max)
        remove_legacy_date = bool(record and record.date and stored_day is None and st.checkbox("Remove saved date"))
    with right:
        clock = st.time_input("Time (optional)", value=stored_time, step=60)
        remove_time = bool(record and record.time and st.checkbox("Remove saved time"))
    description = st.text_area("Description (optional)", value=record.description if record else "", height=105)
    # A legacy value the picker cannot represent stays intact unless the user sets a replacement.
    if record and ((record.date and stored_day is None) or (record.time and stored_time is None)):
        st.caption("The picker cannot display a saved date or time. Choose a replacement or remove the saved value.")
    saved_day = day.isoformat() if day else ""
    saved_clock = clock.isoformat(timespec="minutes") if clock else ""
    if record and day is None and stored_day is None:
        saved_day = record.date
    if record and clock is None and stored_time is None:
        saved_clock = record.time
    return {
        "title": title,
        "date": "" if remove_legacy_date else saved_day,
        "time": "" if remove_time else saved_clock,
        "description": description,
    }


def _render_record_dialog(dialog):
    if not _record_dialog_current(dialog):
        return
    record = None
    if dialog.record_id is not None:
        reader = read_note_records if dialog.kind == "note" else read_event_records
        try:
            found = reader(record_id=dialog.record_id)
        except DatabaseError as error:
            st.error(str(error))
            found = None
        record = found[0] if found else None
        if record is None:
            if found == []:
                _invalidate_list_cache(f"{dialog.kind}s_list_cache")
                st.warning(f"This {dialog.kind} is no longer available.")
            if st.button("Close"):
                _close_record_dialog()
                st.rerun()
            return

    with st.container(key="wa_record_dialog"):
        with st.form(f"record_editor_{dialog.token}"):
            if dialog.action == "delete":
                label = f"Note #{record.id}" if dialog.kind == "note" else record.title
                st.html(f'<p class="wa-record-text" dir="auto">{html.escape(label)}</p>')
                st.warning("This will permanently delete the selected record.")
                if dialog.kind == "note":
                    preview, _ = _record_excerpt(record.content)
                    st.html(f'<p class="wa-record-text" dir="auto">{html.escape(preview)}</p>')
            elif dialog.kind == "note":
                content = st.text_area("Note", value=record.content if record else "", height=150)
            else:
                event_fields = _event_form_fields(record)
            left, right = st.columns(2, gap="small")
            save_label = "Delete permanently" if dialog.action == "delete" else "Save"
            with left:
                save = st.form_submit_button(save_label, type="primary", width="stretch")
            with right:
                cancel = st.form_submit_button("Cancel", width="stretch")

    if cancel:
        _close_record_dialog()
        st.rerun()
    if not save:
        return
    if dialog.action == "delete":
        delete = delete_note_record if dialog.kind == "note" else delete_event_record
        _save_record_dialog(dialog, lambda: delete(record.id))
    elif dialog.kind == "note":
        operation = (lambda: update_note_record(record.id, content)) if record else (lambda: create_note_record(content))
        _save_record_dialog(dialog, operation)
    elif record is None:
        _save_record_dialog(dialog, lambda: create_event_record(**event_fields))
    else:
        changes = {name: value for name, value in event_fields.items() if getattr(record, name) != value}
        if not changes:
            _close_record_dialog()
            st.rerun()
        _save_record_dialog(dialog, lambda: update_event_record(record.id, **changes))


def _show_record_dialog(kind):
    dialog = st.session_state.get("record_dialog")
    if dialog and dialog.kind == kind and _record_dialog_current(dialog):
        title = f"{'Confirm delete' if dialog.action == 'delete' else dialog.action.title()} {kind}"
        st.dialog(title, on_dismiss=_close_record_dialog)(_render_record_dialog)(dialog)


def render_notes_workspace():
    _record_heading("note", "Manage your saved notes.")
    with st.container(key="wa_record_tools_notes", gap="xxsmall"):
        search, sort = st.columns([3, 2], gap="small")
        with search:
            query = _record_search("note")
        with sort:
            newest = st.selectbox("Sort notes", ["Newest", "Oldest"], key="records_note_sort",
                                  label_visibility="collapsed", persist_state="session",
                                  on_change=_page_number, args=("note", 0)) == "Newest"

    records = _notes_for_ui()
    if records is not None:
        matches = [note for note in records if query in note.content.casefold()]
        matches.sort(key=lambda note: note.id, reverse=newest)
        note_count = f"{len(records):,} saved {'note' if len(records) == 1 else 'notes'}"
        match_count = f"{len(matches):,} {'match' if len(matches) == 1 else 'matches'}"
        st.caption(f"{match_count} · {note_count}" if query else note_count)
        if matches:
            visible, page, last = _record_page("note", matches)
            for note in visible:
                _note_card(note)
            _record_pagination("note", len(matches), page, last)
        else:
            st.info("No notes match your search." if query else "No saved notes yet. Add your first note when you’re ready.")
    _show_record_dialog("note")


def render_events_workspace():
    _record_heading("event", "Review your schedule.")
    records = _events_for_ui()
    ordered = _events_agenda(records or [], _dashboard_today())
    counters = {
        "Today": sum(section == "Today" for section, _, _ in ordered),
        "Upcoming": sum(section == "Upcoming" for section, _, _ in ordered),
        "All events": len(ordered),
    }
    st.html('<dl class="wa-overview-counts wa-agenda-counts">' + "".join(
        f'<div><dt>{label}</dt><dd>{f"{count:,}" if records is not None else "—"}</dd></div>'
        for label, count in counters.items()
    ) + '</dl>')

    with st.container(key="wa_record_tools_events", gap="xxsmall"):
        query = _record_search("event")
        selected = st.segmented_control("Filter events", list(_EVENT_FILTERS), default="All", required=True,
                                        key="records_event_filter", label_visibility="collapsed",
                                        wrap=True, persist_state="session", on_change=_page_number, args=("event", 0))
    section_filter = _EVENT_FILTERS[selected]
    if records is not None:
        matches = [
            entry for entry in ordered
            if (section_filter is None or entry[0] == section_filter)
            and any(query in field.casefold() for field in (entry[2].title, entry[2].description, entry[2].date))
        ]
        if matches:
            visible, page, last = _record_page("event", matches)
            for section, entries in groupby(visible, key=lambda item: item[0]):
                st.html(f'<h3 class="wa-agenda-section">{section}</h3>')
                for day, events in groupby(entries, key=lambda item: item[1]):
                    if day is not None:
                        heading = f"{day:%A, %B} {day.day}, {day.year}"
                        st.html(f'<h4 class="wa-agenda-date"><time datetime="{day.isoformat()}">{heading}</time></h4>')
                    for _, _, event in events:
                        _event_card(event)
            _record_pagination("event", len(matches), page, last)
        elif records:
            st.info("No events match the current view.")
        else:
            st.info("No saved events yet. Add an event to start your schedule.")
    _show_record_dialog("event")


def _email_approval():
    if "email_approval" not in st.session_state:
        st.session_state.email_approval = EmailApproval()
    return st.session_state.email_approval


def _set_email_draft(draft=None, *, review_token=None, origin=None, provider=None):
    if draft is not None and st.session_state.get("email_draft") is not None:
        return False
    if not _email_approval().invalidate(review_token):
        return False
    st.session_state["email_draft"] = draft
    st.session_state["email_draft_origin"] = origin
    st.session_state["email_draft_provider"] = provider
    st.session_state["email_form_revision"] = st.session_state.get("email_form_revision", 0) + 1
    st.session_state.pop("email_form_error", None)
    st.session_state.pop("email_result", None)
    return True


def _review_email_form(prefix, revision):
    if st.session_state.get("email_form_revision", 0) != revision:
        return
    st.session_state.pop("email_form_error", None)
    try:
        draft = make_email_draft(
            st.session_state[f"{prefix}_recipient"], st.session_state[f"{prefix}_subject"],
            st.session_state[f"{prefix}_body"],
        )
        files = st.session_state.get(f"{prefix}_files") or []
        if len(files) > MAX_EMAIL_ATTACHMENTS:
            raise EmailValidationError(f"Select up to {MAX_EMAIL_ATTACHMENTS} email attachments.")
        if sum(file.size for file in files) > MAX_EMAIL_ATTACHMENT_BYTES:
            raise EmailValidationError("Email attachments must total 10 MB or less.")
        # Only the dedicated email dialog can supply bytes to the approval snapshot.
        attachments = tuple(EmailAttachment(file.name, _read_attachment_bytes(file)) for file in files)
        st.session_state["email_draft"] = draft
        _email_approval().prepare(draft, attachments)
    except (EmailValidationError, AttachmentExtractionError) as error:
        st.session_state["email_form_error"] = str(error)


def _edit_email_review(token):
    if _email_approval().invalidate(token):
        st.session_state["email_form_revision"] = st.session_state.get("email_form_revision", 0) + 1


def _cancel_email(token=None, *, revision=None):
    if revision is not None and st.session_state.get("email_form_revision", 0) != revision:
        return
    if _set_email_draft(review_token=token):
        st.session_state["email_result"] = DeliveryResult("cancelled", "Draft cancelled.")


def _confirm_email(token):
    draft = st.session_state.get("email_draft")
    result = _email_approval().confirm(token, arabic=bool(draft and prefers_arabic(draft.body)))
    if result.status != "rejected":
        if result.status not in {"failed", "uncertain"}:
            for key in ("email_draft", "email_draft_origin", "email_draft_provider"):
                st.session_state.pop(key, None)
        st.session_state["email_result"] = result


@st.dialog("✉️ Email Drafts", width="large")
def open_email_dialog():
    result = st.session_state.get("email_result")
    if result:
        if result.status == "accepted":
            st.success(result.message)
        elif result.status in {"failed", "uncertain"}:
            if result.status == "uncertain":
                st.warning(result.message)
            else:
                st.error(result.message)
            if draft := st.session_state.get("email_draft"):
                st.text(draft.subject)
                st.code(draft.body, language=None, wrap_lines=True)
                st.button("Dismiss draft", on_click=_set_email_draft)
                return
        else:
            st.info(result.message)
        st.button("New draft", on_click=_set_email_draft)
        return

    review = _email_approval().review
    if review:
        st.subheader("Review email before sending")
        st.text(f"Recipient: {review.draft.recipient}")
        st.text(f"Subject: {review.draft.subject}")
        st.caption("Message")
        st.code(review.draft.body, language=None, wrap_lines=True)
        st.caption("Attachments")
        if review.attachments:
            for attachment in review.attachments:
                st.text(f"{attachment.name} · {_format_file_size(len(attachment.data))}")
        else:
            st.text("No attachments selected.")
        confirm, edit, cancel = st.columns(3)
        with confirm:
            st.button("Confirm send", key=f"email_confirm_{review.token}", on_click=_confirm_email, args=(review.token,))
        with edit:
            st.button("Edit draft", key=f"email_edit_{review.token}", on_click=_edit_email_review, args=(review.token,))
        with cancel:
            st.button("Cancel", key=f"email_cancel_{review.token}", on_click=_cancel_email, args=(review.token,))
        return

    draft = st.session_state.get("email_draft")
    if draft and (provider := st.session_state.get("email_draft_provider")):
        st.caption(f"Pending draft from a {PROVIDERS[provider].label} chat request. Verify the recipient and facts before sending.")
    revision = st.session_state.get("email_form_revision", 0)
    prefix = f"email_draft_{revision}"
    with st.form(prefix):
        st.text_input("Recipient", value=draft.recipient if draft else "", key=f"{prefix}_recipient", max_chars=254)
        st.text_input("Subject", value=draft.subject if draft else "", key=f"{prefix}_subject", max_chars=200)
        st.text_area("Message", value=draft.body if draft else "", key=f"{prefix}_body", max_chars=50000)
        st.file_uploader(
            "Email attachments", accept_multiple_files=True, max_upload_size=MAX_UPLOAD_SIZE_MB,
            key=f"{prefix}_files",
            help="Select files for this draft. Chat attachments are separate. After editing, select the files again.",
        )
        st.form_submit_button("Review draft", on_click=_review_email_form, args=(prefix, revision))
    if st.session_state.get("email_form_error"):
        st.error(st.session_state["email_form_error"])
    st.button("Cancel", key=f"{prefix}_cancel", on_click=_cancel_email, kwargs={"revision": revision})


def render_attachment_uploader(workspace):
    widget_key = _attachment_uploader_key(workspace)
    in_composer = workspace == "Chat"
    st.file_uploader(
        f"Upload document ({', '.join(_ATTACHMENT_TYPES)})",
        type=_ATTACHMENT_TYPES,
        max_upload_size=MAX_UPLOAD_SIZE_MB,
        key=widget_key,
        disabled=st.session_state.get("chat_request") is not None,
        on_change=_on_attachment_selection_change,
        args=(workspace, widget_key),
        label_visibility="collapsed" if in_composer else "visible",
    )


def render_files_workspace(active):
    st.html("<h2 class='wa-card-title'>File Upload Manager</h2>")
    # Keep Files mounted so the native picker retains its selection on navigation.
    render_attachment_uploader("Files")
    if not active:
        return
    st.html('<span hidden class="wa-files-current"></span>')
    attachment = st.session_state.get("attachment")
    if attachment:
        render_attachment_preview(attachment)
        if attachment.status == "ready":
            st.success(("Ready · Text extracted.", "جاهز · تم استخراج النص.")[prefers_arabic(attachment.text)])
            for disclosure in attachment.limits:
                st.caption(disclosure)
        elif attachment.status == "failed":
            arabic = prefers_arabic(attachment.name)
            label = ("Failed", "فشل الاستخراج")[arabic]
            st.error(f"{label} · {_attachment_failure_notice(attachment, arabic)}")
        else:
            st.info("Consumed · This file was sent. Upload it again to attach it to another message.")
        st.button("Clear Attachment", use_container_width=True, on_click=clear_attachment)
    else:
        st.caption("No attachment selected.")

def _token_counts_text(tokens):
    values = (f"{value:,}" if value is not None else "—" for value in tokens)
    count_in, count_out, total = values
    return f"Input {count_in} · Output {count_out} · Total {total}"


def _render_token_usage():
    last, session, models = _session_usage().snapshot()
    st.markdown("#### Token Usage")
    label = PROVIDERS[st.session_state.selected_provider].label
    st.caption(f"Selected model · {label} / {st.session_state.selected_model_id}")
    if last is None:
        st.caption("No requests in this usage session.")
    else:
        st.markdown("**Last request**")
        st.caption(
            f"{PROVIDERS[last.provider].label} / {last.model_id} · {request_label(last.status)} · "
            f"Model calls {last.model_calls} · Metadata {last.metadata}"
        )
        st.caption(_token_counts_text(last.tokens))
        if last.estimated_budget_tokens is not None:
            st.caption(f"Local Groq budget estimate · {last.estimated_budget_tokens:,} tokens reserved")

    st.markdown("**Session usage**")
    st.caption(_token_counts_text(session.tokens))
    st.caption(f"{session.requests} requests · {session.model_calls} model calls · {session.incomplete} with incomplete metadata")
    if models:
        with st.expander("Usage by provider and model"):
            for (provider, model_id), summary in models.items():
                st.markdown(f"**{PROVIDERS[provider].label} / {model_id}**")
                st.caption(_token_counts_text(summary.tokens))
                st.caption(
                    f"{summary.requests} requests · {summary.model_calls} model calls · "
                    f"{summary.incomplete} with incomplete metadata"
                )
    st.caption("Totals include reported tokens only. A dash indicates unavailable metadata.")
    st.caption(f"Initial context limit · {context_max_chars():,} serialized characters, including any bound tool schemas.")
    st.button("Reset Usage", on_click=_reset_usage)


def render_settings_workspace():
    st.html("<h2 class='wa-card-title'>System Settings</h2>")

    st.markdown("**Theme Preference:**")
    if st.button(f"Switch to {'Light Mode' if st.session_state.dark_mode else 'Dark Mode'}", use_container_width=True):
        st.session_state.dark_mode = not st.session_state.dark_mode
        st.rerun()

    st.markdown("**Conversation:**")
    if st.button("🗑️ Clear Chat History", use_container_width=True):
        clear_chat()

    with st.expander("Advanced Settings", icon=":material/tune:", key="wa_advanced_settings",
                     on_change="rerun") as advanced:
        if advanced.open:
            _model_selector("Active model", "settings_model_select")
            label = PROVIDERS[st.session_state.selected_provider].label
            st.caption(f"Chat messages and attached document text are processed by {label} when you send them.")
            st.caption("Provider connection configured." if provider_key(st.session_state.selected_provider)
                       else "Provider connection missing.")
            with st.container(key="wa_token_usage", gap="xxsmall"):
                _render_token_usage()
            with st.expander("Technical diagnostics"):
                st.caption(f"{len(TOOL_DISPLAY_NAMES)} available tools · {len(st.session_state.messages)} conversation messages")
                if st.session_state.selected_provider == "groq":
                    budget = GroqBudget.configured()
                    st.caption(f"Groq context allowance · {budget.call_tokens:,} reserved tokens per call "
                               f"· {budget.request_tokens:,} per request")
                if notice := st.session_state.get("context_notice"):
                    st.caption(notice)
                if attachment := st.session_state.get("attachment"):
                    count = getattr(attachment, "extracted_chars", None)
                    if count is not None:
                        st.caption(f"{count:,} extracted characters")
                    for disclosure in attachment.limits:
                        st.caption(disclosure)
                    if attachment.error:
                        st.text(attachment.error)
                render_chat_activity(technical=True)
                if details := st.session_state.get("agent_feedback"):
                    st.text(details)
    st.caption(f"Workflow Agent v{__version__} • Powered by LangChain")

# ==========================================
# SIDEBAR RECONSTRUCTION (Matches Mockup)
# ==========================================

st.session_state.setdefault("workspace_page", "Chat")
st.session_state.setdefault("workspace_revision", 0)
workspace_page = st.session_state.workspace_page


def _workspace_button(page, icon):
    st.button(
        page, icon=icon, key=f"sb_btn_{page.lower()}", width="stretch",
        type="primary" if workspace_page == page else "secondary",
        on_click=_select_workspace, args=(page,),
    )


with st.sidebar:
    st.html(
        '<div class="wa-sidebar-brand"><div class="wa-agent-avatar" aria-hidden="true">'
        '<span class="wa-robot-icon"></span></div><span>Workflow Agent</span></div>'
    )
    with st.container(key="wa_sidebar_nav", gap="xxsmall"):
        st.html('<div class="wa-sidebar-section-title">Workspace</div>')
        _workspace_button("Chat", ":material/chat:")
        _workspace_button("Files", ":material/folder:")
        _workspace_button("Events", ":material/calendar_month:")
        _workspace_button("Notes", ":material/description:")
        st.divider()
        st.html('<div class="wa-sidebar-section-title">System</div>')
        _workspace_button("Settings", ":material/settings:")
        st.button(
            "Automation", icon=":material/widgets:", key="sb_automation_placeholder",
            help="Automation is unavailable.", disabled=True, width="stretch",
        )

# ==========================================
# MAIN WORKSPACE HEADER (Matches Mockup)
# ==========================================
with st.container(key="wa_header_frame"):
    header_col1, header_col2 = st.columns([3, 2], vertical_alignment="center")

with header_col1:
    st.html(
        '<h1 class="wa-page-title">Workflow Agent</h1>'
        '<p class="wa-page-description">AI-Powered Workflow Assistant</p>'
    )

with header_col2, st.container(
    key="wa_header_actions", horizontal=True, horizontal_alignment="right", vertical_alignment="center", gap="small"
):
    with st.popover("Notifications", icon=":material/notifications:"):
        st.markdown("**Notifications**")
        if st.session_state.get("agent_feedback"):
            st.caption(request_label(st.session_state.get("agent_feedback_status", "failed")))
        else:
            st.caption("No request errors.")
        attachment = st.session_state.get("attachment")
        if attachment and attachment.status == "ready":
            st.text(f"File ready: {attachment.name}")

    email_label = "Review email draft" if st.session_state.get("email_draft") else "Email drafts"
    if st.button(email_label, key="open_email_dialog", icon=":material/mail:"):
        open_email_dialog()

    theme_icon = ":material/light_mode:" if st.session_state.dark_mode else ":material/dark_mode:"
    if st.button("Theme", icon=theme_icon, key="hdr_theme_toggle_btn"):
        st.session_state.dark_mode = not st.session_state.dark_mode
        st.rerun()

# ==========================================
# MAIN WORKSPACE 2-COLUMN GRID (Matches Mockup)
# ==========================================
with st.container(key="wa_workspace"):
    col_left, col_right = st.columns([1.65, 1], gap="medium")

# ------------------------------------------
# LEFT COLUMN: Chat Card & Tool Activity Card
# ------------------------------------------
def render_chat_composer(disabled):
    with st.container(key="wa_composer", gap="xxsmall"):
        attachment = st.session_state.get("attachment")
        if attachment and attachment.status != "consumed":
            with st.container(key="wa_composer_preview", gap="xxsmall"):
                preview, remove = st.columns([8, 1], gap="xxsmall", vertical_alignment="center")
                with preview:
                    request = st.session_state.get("chat_request")
                    render_attachment_preview(attachment, compact=True,
                                              processing=request is not None and request.attachment is attachment)
                with remove:
                    st.button(
                        "Remove attachment", icon=":material/close:", key="chat_remove_attachment",
                        type="tertiary", on_click=clear_attachment, disabled=disabled,
                    )
                if attachment.status == "failed":
                    st.caption(("Try another copy or remove this attachment.",
                                "جرّب نسخة أخرى أو أزل هذا المرفق.")[prefers_arabic(attachment.name)])
            if attachment.status == "ready":
                render_document_actions(attachment, disabled)
        with st.container(key="wa_composer_entry", gap="xxsmall"):
            attach, entry = st.columns([1, 10], gap="xxsmall", vertical_alignment="bottom")
            with attach:
                with st.popover(
                    "Attach document", icon=":material/attach_file:", key="chat_attachment_menu",
                    type="tertiary", width="stretch", on_change=_on_chat_attachment_menu_change,
                    disabled=disabled, wrap=False,
                    help=f"{', '.join(kind.upper() for kind in _ATTACHMENT_TYPES)} · {MAX_UPLOAD_SIZE_MB} MB max",
                ) as attachment_menu:
                    if attachment_menu.open:
                        render_attachment_uploader("Chat")
            with entry:
                revision = st.session_state.get("chat_input_revision", 0)
                input_key = f"chat_prompt_{revision}"
                st.chat_input(
                    "Type a message...", key=input_key, disabled=disabled,
                    on_submit=_queue_chat_request, args=(input_key, revision),
                )


def render_chat_workspace():
    with st.container(key="wa_chat_panel", gap="small"):
        c_head_title, c_head_dots = st.columns([10, 1], gap="small", vertical_alignment="center")
        with c_head_title:
            st.html("<h2 class='wa-card-title'>Chat</h2>")
        with c_head_dots:
            with _workspace_menu("chat"):
                if st.button("🗑️ Clear Chat", key="chat_opt_clear", use_container_width=True):
                    clear_chat()
        render_chat_messages()

        request = st.session_state.get("chat_request")
        render_chat_composer(disabled=request is not None)

    with st.container(key="wa_activity_panel", gap="small"):
        t_head_title, t_head_dots = st.columns([10, 1], gap="small", vertical_alignment="center")
        with t_head_title:
            st.html("<h2 class='wa-card-title'>Tool Activity</h2>")
        with t_head_dots:
            with _workspace_menu("activity"):
                st.caption("Shows observed tool results and pending email approval.")
        render_chat_activity()
        if request:
            progress = st.empty()

    if request:
        with progress.container():
            if _process_chat_request(request):
                st.rerun()

# ------------------------------------------
# RIGHT COLUMN: Notes, Events & Uploaded Files
# ------------------------------------------
with col_left:
    feedback_slot = st.empty()
    if crud_feedback := st.session_state.pop("crud_feedback", None):
        if crud_feedback.ok:
            feedback_slot.success(crud_feedback.message)
        else:
            feedback_slot.error(crud_feedback.message)

    # This is the only always-mounted manager. Its CSS-hidden state preserves
    # the native file picker across pages while leaving it out of tab order.
    with st.container(key="wa_manager_files", gap="small"):
        render_files_workspace(workspace_page == "Files")

    if workspace_page == "Chat":
        render_chat_workspace()
    elif workspace_page != "Files":
        render_workspace = {
            "Notes": render_notes_workspace,
            "Events": render_events_workspace,
            "Settings": render_settings_workspace,
        }[workspace_page]
        with st.container(key=f"wa_manager_{workspace_page.lower()}", gap="small"):
            render_workspace()

@st.fragment(run_every=15)
def _watch_dashboard_date():
    if (
        st.session_state.get("chat_request") is None
        and st.session_state.dashboard_date != _dashboard_today()
    ):
        st.rerun()


def _daily_events(records, today):
    scheduled = []
    for event in records:
        try:
            event_date = date.fromisoformat(event.date)
        except (TypeError, ValueError):
            continue
        if event_date >= today and event_date.isoformat() == event.date:
            scheduled.append((event_date, event))
    scheduled.sort(key=lambda item: (item[0], not item[1].time, item[1].time, item[1].id))
    return (
        [event for event_date, event in scheduled if event_date == today],
        [(event_date, event) for event_date, event in scheduled if event_date > today],
    )


def _upcoming_detail(event_date, event, today):
    time_label = event.time or "No time set"
    label = "Tomorrow · " if event_date - today == timedelta(days=1) else ""
    return f"{label}{event.date} · {time_label}"


def _dashboard_heading(title):
    left, right = st.columns([7, 1], gap="small", vertical_alignment="center")
    with left:
        st.html(f'<h2 class="wa-card-title">{html.escape(title)}</h2>')
    return right


def render_daily_dashboard():
    today = _dashboard_today()
    st.session_state.dashboard_date = today
    _watch_dashboard_date()
    events = _events_for_ui()
    todays, upcoming = _daily_events(events or [], today)
    count_today = len(todays) if events is not None else "—"
    count_upcoming = len(upcoming) if events is not None else "—"

    with st.container(key="wa_overview_panel", gap="small"):
        st.html(
            '<h2 class="wa-card-title">Today’s Overview</h2>'
            f'<p class="wa-overview-date"><time datetime="{today.isoformat()}">'
            f'{today:%A, %B} {today.day}</time></p>'
            '<dl class="wa-overview-counts">'
            f'<div><dt>Today</dt><dd>{count_today}</dd></div>'
            f'<div><dt>Upcoming</dt><dd>{count_upcoming}</dd></div></dl>'
        )

    with st.container(key="wa_events_panel", gap="small"):
        with _dashboard_heading("Schedule"), _workspace_menu("events"):
            st.button(
                "Open Events Manager", key="e_open_mgr", width="stretch",
                on_click=_select_workspace, args=("Events",),
            )
        with st.container(key="wa_schedule_today", gap="xxsmall"):
            st.html('<h3 class="wa-schedule-label">TODAY</h3>')
            if events is not None and not todays:
                st.caption("No events scheduled for today.")
            elif todays:
                render_dashboard_rows(
                    ("events", event.title, event.time or "No time set", None) for event in todays
                )

        with st.container(key="wa_schedule_upcoming", gap="xxsmall"):
            st.html('<h3 class="wa-schedule-label">UPCOMING</h3>')
            if events is not None and not upcoming:
                st.caption("No upcoming events.")
            elif upcoming:
                render_dashboard_rows(
                    ("events", event.title, _upcoming_detail(event_date, event, today), None)
                    for event_date, event in upcoming[:3]
                )

    with st.container(key="wa_notes_panel", gap="small"):
        with _dashboard_heading("Recent Notes"), _workspace_menu("notes"):
            st.button(
                "Open Notes Manager", key="n_open_mgr", width="stretch",
                on_click=_select_workspace, args=("Notes",),
            )
            st.divider()
            st.caption("Quick Add Note:")
            quick_note = st.text_input("Note:", placeholder="Write note...", key="n_quick_in")
            if st.button("Add", key="n_quick_add", use_container_width=True):
                _finish_crud("notes_list_cache", create_note_record(quick_note))
        notes = _notes_for_ui()
        if notes == []:
            st.caption("No notes to display.")
        elif notes:
            # SQLite exposes an increasing ID and no modification timestamp.
            recent = sorted(notes, key=lambda note: note.id, reverse=True)[:3]
            render_dashboard_rows(
                ("notes", f"Note #{note.id}", _short_preview(note.content, 140), None)
                for note in recent
            )

    with st.container(key="wa_files_panel", gap="small"):
        attachment = st.session_state.get("attachment")
        with _dashboard_heading("Current Attachment"), _workspace_menu("files"):
            st.button(
                "Open File Uploader", key="f_open_mgr", width="stretch",
                on_click=_select_workspace, args=("Files",),
            )
            if attachment:
                st.button(
                    "Clear Attachment", key="f_clear_btn", use_container_width=True, on_click=clear_attachment,
                )
        if attachment:
            render_attachment_preview(attachment)
        else:
            st.caption("No attachment selected.")


with col_right:
    render_daily_dashboard()
